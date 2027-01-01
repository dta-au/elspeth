"""Tests for BlobServiceImpl — audit-critical blob persistence and lifecycle.

Security boundaries tested:
- Content hash integrity (AD-5/AD-7: hash must match for lineage verification)
- Session-scoped isolation (blobs cannot leak across sessions)
- Active-run deletion guard (cannot destroy evidence during a live run)
- Filename sanitization (path traversal defense at the storage layer)
- Status lifecycle (pending -> ready/error only; no backwards transitions)
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import importlib
import json
import multiprocessing
import os
import threading
from collections.abc import Callable, Iterator, Mapping
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, BinaryIO
from uuid import UUID, uuid4

import pytest
import structlog
from sqlalchemy import delete, event, func, insert, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import StaticPool

from elspeth.contracts.composer_effect_receipts import ComposerToolCall, EffectArgumentsDigest, UserRequest
from elspeth.contracts.enums import CreationModality
from elspeth.contracts.errors import AuditIntegrityError, FrameworkBugError
from elspeth.contracts.hashing import stable_hash
from elspeth.contracts.session_operation import SessionOperationContext, SessionOperationKind
from elspeth.web.async_workers import run_sync_in_worker
from elspeth.web.blobs import service as blob_service_module
from elspeth.web.blobs.protocol import (
    BlobActiveRunError,
    BlobContentMissingError,
    BlobForkCleanupError,
    BlobForkCleanupResult,
    BlobForkFenceLostError,
    BlobForkPlanEntry,
    BlobForkWriteFence,
    BlobInProgressForkError,
    BlobIntegrityError,
    BlobNotFoundError,
    BlobPendingProposalError,
    BlobQuotaExceededError,
    BlobRecord,
    fork_blob_id,
)
from elspeth.web.blobs.service import (
    BlobServiceImpl,
    content_hash,
    inline_custody_blob_id,
    sanitize_filename,
)
from elspeth.web.coordination.database_clock import database_now
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import (
    blobs_table,
    chat_messages_table,
    composition_proposals_table,
    session_operation_receipts_table,
    sessions_table,
)
from elspeth.web.sessions.protocol import CompositionValidationError
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.telemetry import _FakeCounter, build_sessions_telemetry
from tests.fixtures.identities import ensure_test_identity
from tests.helpers.composer_effect_origins import composer_origin
from tests.helpers.session_fences import fenced_operation_context, seed_live_compose_context, seed_live_operation_context
from tests.helpers.stage_entry import require_stage_entry
from tests.unit.web.sessions.session_test_authority import FencedSessionServiceHarness

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(params=[pytest.param("memory", id=pytest.HIDDEN_PARAM)])
def db_engine(request, tmp_path):
    """Concurrent readers need separate SQLite connections for independent BEGINs."""
    if request.param == "file":
        engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
        initialize_session_schema(engine)
        return engine
    engine = create_session_engine(
        "sqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    initialize_session_schema(engine)
    return engine


@pytest.fixture()
def session_id(db_engine) -> UUID:
    """Insert a session row and return its ID — blobs have FK to sessions."""
    sid = str(uuid4())
    now = datetime.now(UTC)
    with db_engine.begin() as conn:
        ensure_test_identity(conn, identity_id="test-user")
        conn.execute(
            sessions_table.insert().values(
                id=sid,
                user_id="test-user",
                auth_provider_type="local",
                title="Test Session",
                created_at=now,
                updated_at=now,
            )
        )
    return UUID(sid)


@pytest.fixture()
def blob_service(db_engine, tmp_path) -> BlobServiceImpl:
    """BlobServiceImpl backed by the shared engine and a temp directory."""
    return BlobServiceImpl(db_engine, tmp_path)


@pytest.fixture()
def compose_context(db_engine, session_id) -> SessionOperationContext:
    """Live COMPOSE fence for the fixture session: admitted to create, read and delete.

    Seeded through the real fence row so the service's authority CAS and
    custody read pass honestly. A session holds one fence, so a test that
    also needs an EXECUTE context (``execute_context``, or an inline
    ``seed_live_operation_context``) must sequence: compose-fenced effects
    first, then seed EXECUTE.
    """
    return seed_live_compose_context(db_engine, session_id)


def _execute_context(db_engine, session_id) -> SessionOperationContext:
    """Seed a live EXECUTE fence for ``session_id`` (replacing any COMPOSE fence) and return it."""
    return seed_live_operation_context(db_engine, session_id, operation_kind=SessionOperationKind.EXECUTE)


async def _seed_active_run(
    db_engine,
    session_id: UUID,
    *,
    session_operation_context: SessionOperationContext,
    source: dict[str, Any],
    nodes: list[dict[str, Any]] | None = None,
    status: str = "pending",
    validation_errors: tuple[CompositionValidationError, ...] | None = None,
) -> str:
    """Seed a composition state through the REAL writer, attach a run, return its id.

    A direct ``composition_states_table.insert()`` must not be used to pin the
    active-run retention guard. Since ``f0fd36087`` (2026-05) every production
    writer folds ``source`` into ``sources`` and stores each JSON column wrapped
    as ``{"_version": 1, "data": ...}``; a hand-seeded row with a populated,
    bare ``source`` is a shape the database never contains. Pinning the guard
    against that shape is exactly how ``elspeth-3db5745ba7`` stayed green while
    production raised ``TypeError`` (500) on every blob delete or replace under
    a pending or running run. Routing through ``save_composition_state`` keeps
    these tests sensitive to the storage shape they exist to defend.
    """
    from elspeth.web.sessions.models import runs_table
    from elspeth.web.sessions.protocol import CompositionStateData
    from elspeth.web.sessions.service import SessionServiceImpl
    from elspeth.web.sessions.telemetry import build_sessions_telemetry

    sessions = SessionServiceImpl(
        db_engine,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test"),
    )
    # The caller's live COMPOSE context drives the real writer. Seeding a fresh
    # fence here would replace the session's one fence row and silently stale
    # the context the test goes on to use for its blob effects.
    context = session_operation_context
    state = await sessions.save_composition_state(
        session_id,
        CompositionStateData(
            source=source,
            nodes=nodes if nodes is not None else [],
            edges=[],
            outputs=[],
            metadata_={"name": "Test", "description": ""},
            is_valid=True,
            validation_errors=validation_errors,
        ),
        provenance="session_seed",
        session_operation_context=context,
    )

    run_id = str(uuid4())
    with db_engine.begin() as conn:
        conn.execute(
            runs_table.insert().values(
                id=run_id,
                session_id=str(session_id),
                state_id=str(state.id),
                status=status,
                started_at=datetime(2026, 1, 1, tzinfo=UTC),
                rows_processed=0,
                rows_failed=0,
            )
        )
    return run_id


_RUN_SOURCE: dict[str, Any] = {
    "plugin": "csv",
    "on_success": "output",
    "on_validation_failure": "quarantine",
    "options": {"path": "/data/external/input.csv"},
}


def _pending_output_record(blob_service: BlobServiceImpl, session_id: UUID, filename: str) -> BlobRecord:
    """The record a producer hands the facet to reserve a run output: pending, zero size, no hash."""
    blob_id = uuid4()
    storage = blob_service._storage_path(str(session_id), str(blob_id), filename)
    storage.parent.mkdir(parents=True, exist_ok=True)
    return BlobRecord(
        id=blob_id,
        session_id=session_id,
        filename=filename,
        mime_type="text/csv",
        size_bytes=0,
        content_hash=None,
        storage_path=str(storage),
        created_at=datetime.now(UTC),
        created_by="pipeline",
        source_description=None,
        status="pending",
        creation_modality=CreationModality.VERBATIM,
        created_from_message_id=None,
        creating_model_identifier=None,
        creating_model_version=None,
        creating_provider=None,
        creating_composer_skill_hash=None,
        creating_arguments_hash=None,
    )


def reserve_output_blob(
    blob_service: BlobServiceImpl,
    session_id: UUID,
    run_id: UUID,
    execute_context: SessionOperationContext,
    *,
    filename: str = "output.csv",
) -> BlobRecord:
    """Reserve one pending output blob for ``run_id`` the way a producer would: through the facet, under the run's EXECUTE fence.

    The facet binds the reservation to ``execute_context``'s operation, so
    finalize it under the SAME context (a fresh ``_execute_context`` seed
    is a different operation and the facet refuses it as an anomaly).
    """
    record = _pending_output_record(blob_service, session_id, filename)

    def _reserve(transaction) -> BlobRecord:
        reserved = transaction.blobs.reserve_pending_output_blob(record=record)
        transaction.blobs.insert_blob_run_link(blob_id=record.id, run_id=run_id, direction="output")
        return reserved

    return blob_service._session_operation_authority.mutate(execute_context, _reserve)


def _seed_pending_blob(db_engine, blob_service: BlobServiceImpl, session_id: UUID, filename: str = "output.csv") -> BlobRecord:
    """Insert the row ``create_blob``'s reservation phase leaves before finalization.

    Pending, zero size, no hash, no custody columns — the exact column set of
    ``_insert_pending_blob_row`` — for tests of what a not-yet-ready row must
    refuse (reads, copies). Run outputs are reserved through
    :func:`reserve_output_blob` instead, as production would.
    """
    record = _pending_output_record(blob_service, session_id, filename)
    with db_engine.begin() as conn:
        conn.execute(
            blobs_table.insert().values(
                id=str(record.id),
                session_id=str(session_id),
                filename=record.filename,
                mime_type=record.mime_type,
                size_bytes=0,
                content_hash=None,
                storage_path=record.storage_path,
                created_at=record.created_at,
                created_by=record.created_by,
                source_description=None,
                status="pending",
                creation_modality=record.creation_modality.value,
                created_from_message_id=None,
                creating_model_identifier=None,
                creating_model_version=None,
                creating_provider=None,
                creating_composer_skill_hash=None,
                creating_arguments_hash=None,
            )
        )
    return record


# ---------------------------------------------------------------------------
# sanitize_filename — path traversal defense
# ---------------------------------------------------------------------------


class TestSanitizeFilename:
    """B5: filename sanitization prevents path traversal at the storage layer."""

    def test_path_traversal_strips_directory_components(self) -> None:
        assert sanitize_filename("../../etc/passwd") == "passwd"

    def test_absolute_path_strips_to_basename(self) -> None:
        assert sanitize_filename("/absolute/path/file.csv") == "file.csv"

    def test_normal_filename_passes_through(self) -> None:
        assert sanitize_filename("normal.csv") == "normal.csv"

    @pytest.mark.parametrize("name", [" ", "folder/\t\u2003", " " * 200 + "a"])
    def test_stored_upload_name_must_include_more_than_whitespace(self, name: str) -> None:
        with pytest.raises(ValueError, match="blank"):
            sanitize_filename(name)
        assert sanitize_filename(" my data.csv ") == " my data.csv "

    def test_dot_raises(self) -> None:
        with pytest.raises(ValueError, match="Invalid filename"):
            sanitize_filename(".")

    def test_dotdot_raises(self) -> None:
        with pytest.raises(ValueError, match="Invalid filename"):
            sanitize_filename("..")

    def test_empty_string_raises(self) -> None:
        with pytest.raises(ValueError, match="Invalid filename"):
            sanitize_filename("")

    def test_nul_raises(self) -> None:
        with pytest.raises(ValueError, match="Invalid filename"):
            sanitize_filename("report\0.csv")

    def test_long_filename_truncated(self) -> None:
        long_name = "a" * 300 + ".csv"
        result = sanitize_filename(long_name)
        assert len(result.encode("utf-8")) <= 200

    def test_oversized_suffix_stays_within_byte_cap(self) -> None:
        result = sanitize_filename("report." + "x" * 250)
        assert result
        assert len(result.encode("utf-8")) <= 200

    def test_oversized_unicode_suffix_stays_within_byte_cap(self) -> None:
        result = sanitize_filename("report." + "é" * 200)
        assert result
        assert len(result.encode("utf-8")) <= 200


# ---------------------------------------------------------------------------
# content_hash — audit integrity
# ---------------------------------------------------------------------------


class TestContentHash:
    """AD-5/AD-7: content hash must be SHA-256 for lineage verification."""

    def test_known_input(self) -> None:
        expected = "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
        assert content_hash(b"hello") == expected

    def test_stability(self) -> None:
        data = b"audit-critical-content"
        assert content_hash(data) == content_hash(data)

    def test_empty_bytes(self) -> None:
        expected = hashlib.sha256(b"").hexdigest()
        assert content_hash(b"") == expected


# ---------------------------------------------------------------------------
# create_blob + read_blob_content — round-trip integrity
# ---------------------------------------------------------------------------


class TestCreateAndRead:
    """Blob creation writes to filesystem and DB; read returns identical bytes."""

    @pytest.mark.asyncio
    async def test_create_blob_and_read(self, blob_service, session_id, tmp_path, db_engine) -> None:
        content = b"col1,col2\na,b\nc,d"
        with fenced_operation_context(db_engine, session_id, operation_kind=SessionOperationKind.CREATE) as create:
            record = await blob_service.create_blob(
                session_id=session_id,
                filename="data.csv",
                content=content,
                mime_type="text/csv",
                created_by="user",
                session_operation_context=create,
                origin=UserRequest(),
            )

        # Record fields
        assert isinstance(record.id, UUID)
        assert record.session_id == session_id
        assert record.filename == "data.csv"
        assert record.mime_type == "text/csv"
        assert record.size_bytes == len(content)
        assert record.status == "ready"
        assert record.created_by == "user"

        # Read back content
        with fenced_operation_context(db_engine, session_id, operation_kind=SessionOperationKind.BLOB_READ) as read:
            read_back = await blob_service.read_blob_content(record.id, session_operation_context=read)
        assert read_back == content

        # File exists on disk
        assert Path(record.storage_path).exists()

    @pytest.mark.asyncio
    async def test_create_blob_with_relative_data_dir_stores_absolute_storage_path(
        self,
        db_engine,
        session_id: UUID,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        compose_context,
    ) -> None:
        """Blob storage paths are internal paths, not data-dir-relative source paths."""
        monkeypatch.chdir(tmp_path)
        blob_service = BlobServiceImpl(db_engine, Path("data"))

        record = await blob_service.create_blob(
            session_id=session_id,
            filename="tickets.csv",
            content=b"ticket_id\nT-001\n",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )

        storage_path = Path(record.storage_path)
        assert storage_path.is_absolute()
        assert storage_path == tmp_path / "data" / "blobs" / str(session_id) / f"{record.id}_tickets.csv"
        assert storage_path.exists()

    @pytest.mark.asyncio
    async def test_create_blob_stores_correct_hash(self, blob_service, session_id, compose_context) -> None:
        """AD-7: stored hash must match content_hash() for the same bytes."""
        content = b"audit-trail-integrity-check"
        record = await blob_service.create_blob(
            session_id=session_id,
            filename="audit.txt",
            content=content,
            mime_type="text/plain",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        assert record.content_hash == content_hash(content)

    @pytest.mark.asyncio
    async def test_create_blob_hashes_content_off_the_event_loop(
        self, blob_service, session_id, compose_context, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Hashing a whole upload (up to the session quota) must not stall the loop."""
        loop_thread = threading.get_ident()
        hashed_on: list[int] = []
        original = blob_service_module.content_hash

        def recording_content_hash(data: bytes) -> str:
            hashed_on.append(threading.get_ident())
            return original(data)

        monkeypatch.setattr(blob_service_module, "content_hash", recording_content_hash)

        record = await blob_service.create_blob(
            session_id=session_id,
            filename="audit.txt",
            content=b"hash me in a worker",
            mime_type="text/plain",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )

        assert record.content_hash == original(b"hash me in a worker")
        assert hashed_on
        assert loop_thread not in hashed_on


# ---------------------------------------------------------------------------
# list_blobs — session-scoped isolation
# ---------------------------------------------------------------------------


class TestListBlobs:
    """Session scoping: blobs from one session must not leak into another."""

    @pytest.mark.asyncio
    async def test_list_blobs_returns_session_scoped(self, blob_service, db_engine, compose_context) -> None:
        now = datetime.now(UTC)
        s1_id = UUID(str(uuid4()))
        s2_id = UUID(str(uuid4()))

        with db_engine.begin() as conn:
            for sid, uid, title in [
                (str(s1_id), "user-a", "Session 1"),
                (str(s2_id), "user-b", "Session 2"),
            ]:
                ensure_test_identity(conn, identity_id=uid)
                conn.execute(
                    sessions_table.insert().values(
                        id=sid,
                        user_id=uid,
                        auth_provider_type="local",
                        title=title,
                        created_at=now,
                        updated_at=now,
                    )
                )

        # Each create runs under ITS OWN session's fence: a context for one
        # session cannot create in another (the service refuses that outright).
        await blob_service.create_blob(
            session_id=s1_id,
            filename="s1.csv",
            content=b"session-1",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=seed_live_compose_context(db_engine, s1_id),
            origin=UserRequest(),
        )
        await blob_service.create_blob(
            session_id=s2_id,
            filename="s2.csv",
            content=b"session-2",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=seed_live_compose_context(db_engine, s2_id),
            origin=UserRequest(),
        )

        s1_blobs = await blob_service.list_blobs(s1_id)
        s2_blobs = await blob_service.list_blobs(s2_id)

        assert len(s1_blobs) == 1
        assert s1_blobs[0].filename == "s1.csv"
        assert len(s2_blobs) == 1
        assert s2_blobs[0].filename == "s2.csv"


# ---------------------------------------------------------------------------
# delete_blob — file cleanup and active-run guard
# ---------------------------------------------------------------------------


class TestDeleteBlob:
    """Deletion removes file and record; active-run guard prevents evidence destruction."""

    @pytest.mark.asyncio
    async def test_delete_blob_removes_file_and_record(self, blob_service, session_id, db_engine) -> None:
        from pathlib import Path

        with fenced_operation_context(db_engine, session_id, operation_kind=SessionOperationKind.CREATE) as create:
            record = await blob_service.create_blob(
                session_id=session_id,
                filename="delete-me.csv",
                content=b"temporary",
                mime_type="text/csv",
                created_by="user",
                session_operation_context=create,
                origin=UserRequest(),
            )

        storage = Path(record.storage_path)
        assert storage.exists()

        with fenced_operation_context(db_engine, session_id, operation_kind=SessionOperationKind.ARCHIVE) as archive:
            await blob_service.delete_blob(record.id, session_operation_context=archive, origin=UserRequest())

        assert not storage.exists()
        with (
            fenced_operation_context(db_engine, session_id, operation_kind=SessionOperationKind.BLOB_READ) as read,
            pytest.raises(BlobNotFoundError),
        ):
            await blob_service.get_blob(record.id, session_operation_context=read)

    @pytest.mark.asyncio
    async def test_delete_blob_commit_failure_restores_file_and_row_after_restart(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        db_engine,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        compose_context,
    ) -> None:
        """A failed metadata commit must not strand a live row without bytes."""
        content = b"commit-boundary-content"
        record = await blob_service.create_blob(
            session_id=session_id,
            filename="commit-boundary.csv",
            content=content,
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        storage = Path(record.storage_path)
        original_do_commit = db_engine.dialect.do_commit
        fail_next_commit = False
        failure_injected = False

        def arm_delete_commit(_conn, _cursor, statement, _parameters, _context, _executemany) -> None:
            nonlocal fail_next_commit
            if statement.lstrip().upper().startswith("DELETE FROM BLOBS "):
                fail_next_commit = True

        def fail_delete_commit(dbapi_connection) -> None:
            nonlocal fail_next_commit, failure_injected
            if fail_next_commit:
                fail_next_commit = False
                failure_injected = True
                assert not storage.exists(), "commit fault must occur after canonical bytes have been staged"
                raise RuntimeError("injected blob delete commit failure")
            original_do_commit(dbapi_connection)

        monkeypatch.setattr(db_engine.dialect, "do_commit", fail_delete_commit)

        event.listen(db_engine, "before_cursor_execute", arm_delete_commit)
        try:
            with pytest.raises(RuntimeError, match="injected blob delete commit failure"):
                await blob_service.delete_blob(record.id, session_operation_context=compose_context, origin=UserRequest())
        finally:
            event.remove(db_engine, "before_cursor_execute", arm_delete_commit)
        assert failure_injected

        restarted = BlobServiceImpl(db_engine, tmp_path)
        restored = await restarted.get_blob(record.id, session_operation_context=compose_context)
        assert restored.id == record.id
        assert storage.read_bytes() == content
        assert await restarted.read_blob_content(record.id, session_operation_context=compose_context) == content
        assert list(storage.parent.glob(f".{record.id}.delete-*")) == []

    @pytest.mark.asyncio
    async def test_delete_blob_sql_failure_restores_file_before_stage_escapes(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        db_engine,
        tmp_path: Path,
        compose_context,
    ) -> None:
        """A DELETE failure inside the helper restores its unreturned stage."""
        content = b"delete-statement-boundary-content"
        record = await blob_service.create_blob(
            session_id=session_id,
            filename="delete-statement-boundary.csv",
            content=content,
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        storage = Path(record.storage_path)

        def fail_blob_delete(_conn, _cursor, statement, _parameters, _context, _executemany) -> None:
            if statement.lstrip().upper().startswith("DELETE FROM BLOBS"):
                raise RuntimeError("injected blob DELETE failure")

        event.listen(db_engine, "before_cursor_execute", fail_blob_delete)
        try:
            with pytest.raises(RuntimeError, match="injected blob DELETE failure"):
                await blob_service.delete_blob(record.id, session_operation_context=compose_context, origin=UserRequest())
        finally:
            event.remove(db_engine, "before_cursor_execute", fail_blob_delete)

        restarted = BlobServiceImpl(db_engine, tmp_path)
        assert (await restarted.get_blob(record.id, session_operation_context=compose_context)).id == record.id
        assert await restarted.read_blob_content(record.id, session_operation_context=compose_context) == content
        assert list(storage.parent.glob(f".{record.id}.delete-*")) == []

    @pytest.mark.asyncio
    async def test_delete_blob_staging_fsync_failure_restores_file_before_stage_escapes(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        db_engine,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        compose_context,
    ) -> None:
        """A staging fsync failure must not strand live metadata without bytes."""
        content = b"staging-fsync-boundary-content"
        record = await blob_service.create_blob(
            session_id=session_id,
            filename="staging-fsync-boundary.csv",
            content=content,
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        storage = Path(record.storage_path)
        fsync_calls = 0

        def fail_staging_fsync(_directory: Path) -> None:
            nonlocal fsync_calls
            fsync_calls += 1
            if fsync_calls == 1:
                entered()
                raise OSError("injected staging directory fsync failure")

        monkeypatch.setattr(blob_service_module, "_fsync_parent_directory", fail_staging_fsync)

        with require_stage_entry() as entered, pytest.raises(OSError, match="injected staging directory fsync failure"):
            await blob_service.delete_blob(record.id, session_operation_context=compose_context, origin=UserRequest())

        restarted = BlobServiceImpl(db_engine, tmp_path)
        assert (await restarted.get_blob(record.id, session_operation_context=compose_context)).id == record.id
        assert storage.read_bytes() == content
        assert await restarted.read_blob_content(record.id, session_operation_context=compose_context) == content
        assert list(storage.parent.glob(f".{record.id}.delete-*")) == []

    @pytest.mark.asyncio
    async def test_delete_blob_tombstone_unlink_failure_is_retryable_after_restart(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        db_engine,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        compose_context,
    ) -> None:
        """A committed delete retains enough state to retry a failed unlink."""
        content = b"retry-tombstone-unlink-content"
        record = await blob_service.create_blob(
            session_id=session_id,
            filename="retry-tombstone-unlink.csv",
            content=content,
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        storage = Path(record.storage_path)
        original_unlink = Path.unlink
        fail_tombstone_unlink = True

        def fail_first_tombstone_unlink(path: Path, missing_ok: bool = False) -> None:
            nonlocal fail_tombstone_unlink
            if fail_tombstone_unlink and ".delete-" in path.name:
                fail_tombstone_unlink = False
                entered()
                raise OSError("injected tombstone unlink failure")
            original_unlink(path, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", fail_first_tombstone_unlink)

        with require_stage_entry() as entered, pytest.raises(OSError, match="injected tombstone unlink failure"):
            await blob_service.delete_blob(record.id, session_operation_context=compose_context, origin=UserRequest())

        with pytest.raises(BlobNotFoundError):
            await blob_service.get_blob(record.id, session_operation_context=compose_context)
        tombstones = list(storage.parent.glob(f".{record.id}.delete-*"))
        assert len(tombstones) == 1
        assert tombstones[0].read_bytes() == content

        restarted = BlobServiceImpl(db_engine, tmp_path)
        await restarted.delete_blob(record.id, session_operation_context=compose_context, origin=UserRequest())

        assert list(storage.parent.glob(f".{record.id}.delete-*")) == []

    @pytest.mark.asyncio
    async def test_delete_blob_post_unlink_fsync_failure_is_retryable_after_restart(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        db_engine,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        compose_context,
    ) -> None:
        """A retry repeats directory fsync after unlink succeeded but fsync failed."""
        record = await blob_service.create_blob(
            session_id=session_id,
            filename="retry-post-unlink-fsync.csv",
            content=b"retry-post-unlink-fsync-content",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        storage = Path(record.storage_path)
        fsync_calls = 0

        def fail_first_purge_fsync(_directory: Path) -> None:
            nonlocal fsync_calls
            fsync_calls += 1
            if fsync_calls == 2:
                raise OSError("injected post-unlink directory fsync failure")

        monkeypatch.setattr(blob_service_module, "_fsync_parent_directory", fail_first_purge_fsync)

        with pytest.raises(OSError, match="injected post-unlink directory fsync failure"):
            await blob_service.delete_blob(record.id, session_operation_context=compose_context, origin=UserRequest())

        with pytest.raises(BlobNotFoundError):
            await blob_service.get_blob(record.id, session_operation_context=compose_context)
        assert not storage.exists()
        assert list(storage.parent.glob(f".{record.id}.delete-*")) == []

        restarted = BlobServiceImpl(db_engine, tmp_path)
        await restarted.delete_blob(record.id, session_operation_context=compose_context, origin=UserRequest())

        assert fsync_calls == 3

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tool_name", "arguments"),
        [
            ("set_pipeline", lambda blob_id: {"source": {"blob_id": blob_id}}),
            ("set_source_from_blob", lambda blob_id: {"blob_id": blob_id}),
            ("update_blob", lambda blob_id: {"blob_id": blob_id}),
            ("wire_blob_inline_ref", lambda blob_id: {"blob_id": blob_id}),
            ("patch_node_options", lambda blob_id: {"node_id": "enrich", "patch": {"prompt": {"blob_ref": blob_id}}}),
            ("patch_source_options", lambda blob_id: {"patch": {"prompt": {"blob_ref": blob_id}}}),
            ("patch_output_options", lambda blob_id: {"sink_name": "result", "patch": {"template": {"blob_ref": blob_id}}}),
            pytest.param(
                "set_pipeline",
                lambda blob_id: {"nodes": [{"plugin": "llm", "options": {"prompt_template": {"blob_ref": blob_id}}}]},
                id="set-pipeline-node-prompt",
            ),
            pytest.param(
                "set_pipeline",
                lambda blob_id: {"outputs": [{"plugin": "json", "options": {"template": {"blob_ref": blob_id}}}]},
                id="set-pipeline-output-file",
            ),
            ("upsert_node", lambda blob_id: {"node_id": "enrich", "options": {"prompt": {"blob_ref": blob_id}}}),
            ("set_source", lambda blob_id: {"options": {"prompt": {"blob_ref": blob_id}}}),
            ("set_output", lambda blob_id: {"sink_name": "result", "options": {"template": {"blob_ref": blob_id}}}),
        ],
    )
    async def test_delete_blob_rejects_blob_referenced_by_pending_proposal(
        self,
        blob_service,
        session_id,
        db_engine,
        tool_name,
        arguments,
        compose_context,
    ) -> None:
        contracts = importlib.import_module("elspeth.contracts.blobs")
        pending_error = contracts.BlobPendingProposalError
        record = await blob_service.create_blob(
            session_id=session_id,
            filename="pending-review.csv",
            content=b"review me",
            mime_type="text/csv",
            created_by="assistant",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        now = datetime.now(UTC)
        with db_engine.begin() as conn:
            conn.execute(
                insert(composition_proposals_table).values(
                    id=str(uuid4()),
                    session_id=str(session_id),
                    tool_call_id="call_pending_blob_delete_guard",
                    tool_name=tool_name,
                    status="pending",
                    summary="Review blob-backed pipeline",
                    rationale="Server generated",
                    affects=["source"],
                    arguments_json=arguments(str(record.id)),
                    arguments_redacted_json=arguments(str(record.id)),
                    base_state_id=None,
                    committed_state_id=None,
                    audit_event_id=None,
                    created_at=now,
                    updated_at=now,
                )
            )

        with pytest.raises(pending_error):
            await blob_service.delete_blob(record.id, session_operation_context=compose_context, origin=UserRequest())

        assert Path(record.storage_path).exists()
        assert await blob_service.get_blob(record.id, session_operation_context=compose_context) == record

    @pytest.mark.asyncio
    async def test_delete_blob_allows_blob_only_referenced_by_rejected_proposal(
        self, blob_service, session_id, db_engine, compose_context
    ) -> None:
        record = await blob_service.create_blob(
            session_id=session_id,
            filename="rejected-review.csv",
            content=b"no longer retained",
            mime_type="text/csv",
            created_by="assistant",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        now = datetime.now(UTC)
        with db_engine.begin() as conn:
            conn.execute(
                insert(composition_proposals_table).values(
                    id=str(uuid4()),
                    session_id=str(session_id),
                    tool_call_id="call_rejected_blob_delete_guard",
                    tool_name="set_pipeline",
                    status="rejected",
                    summary="Rejected blob-backed pipeline",
                    rationale="Server generated",
                    affects=["source"],
                    arguments_json={"source": {"blob_id": str(record.id)}},
                    arguments_redacted_json={"source": {"blob_id": str(record.id)}},
                    base_state_id=None,
                    committed_state_id=None,
                    audit_event_id=None,
                    created_at=now,
                    updated_at=now,
                )
            )

        await blob_service.delete_blob(record.id, session_operation_context=compose_context, origin=UserRequest())

        with pytest.raises(BlobNotFoundError):
            await blob_service.get_blob(record.id, session_operation_context=compose_context)

    @pytest.mark.asyncio
    async def test_pending_delete_proposal_retains_its_target_from_a_direct_delete(
        self, blob_service, session_id, db_engine, compose_context
    ) -> None:
        """A staged delete_blob proposal is reviewed evidence over its target.

        Until that proposal settles, a direct (non-proposal) delete of the same
        blob is refused exactly like any other pending reference; only the
        accepting tool path may exclude its own proposal, and it must name it
        (``pending_proposal_reference_id(accepting_proposal_id=...)``).
        """
        record = await blob_service.create_blob(
            session_id=session_id,
            filename="delete-target.csv",
            content=b"delete me",
            mime_type="text/csv",
            created_by="assistant",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        now = datetime.now(UTC)
        with db_engine.begin() as conn:
            conn.execute(
                insert(composition_proposals_table).values(
                    id=str(uuid4()),
                    session_id=str(session_id),
                    tool_call_id="call_delete_blob_proposal",
                    tool_name="delete_blob",
                    status="pending",
                    summary="Delete blob",
                    rationale="Server generated",
                    affects=["blob"],
                    arguments_json={"blob_id": str(record.id)},
                    arguments_redacted_json={"blob_id": str(record.id)},
                    base_state_id=None,
                    committed_state_id=None,
                    audit_event_id=None,
                    created_at=now,
                    updated_at=now,
                )
            )

        with pytest.raises(BlobPendingProposalError):
            await blob_service.delete_blob(record.id, session_operation_context=compose_context, origin=UserRequest())
        assert (await blob_service.get_blob(record.id, session_operation_context=compose_context)).id == record.id

    @pytest.mark.asyncio
    async def test_unrelated_nested_blob_id_does_not_create_pending_retention(
        self, blob_service, session_id, db_engine, compose_context
    ) -> None:
        record = await blob_service.create_blob(
            session_id=session_id,
            filename="unrelated.csv",
            content=b"not a source binding",
            mime_type="text/csv",
            created_by="assistant",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        retained = await blob_service.create_blob(
            session_id, "bound.csv", b"bound", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        now = datetime.now(UTC)
        with db_engine.begin() as conn:
            conn.execute(
                insert(composition_proposals_table).values(
                    id=str(uuid4()),
                    session_id=str(session_id),
                    tool_call_id="call_unrelated_blob_id",
                    tool_name="set_pipeline",
                    status="pending",
                    summary="Unrelated nested value",
                    rationale="Server generated",
                    affects=["node"],
                    arguments_json={
                        "source": {"plugin": "csv", "options": {}},
                        "nodes": [{"options": {"blob_id": str(retained.id)}}],
                        "metadata": {"blob_id": str(record.id)},
                    },
                    arguments_redacted_json={"source": {"plugin": "csv", "options": {}}},
                    base_state_id=None,
                    committed_state_id=None,
                    audit_event_id=None,
                    created_at=now,
                    updated_at=now,
                )
            )

        with pytest.raises(BlobPendingProposalError):
            await blob_service.delete_blob(retained.id, session_operation_context=compose_context, origin=UserRequest())
        await blob_service.delete_blob(record.id, session_operation_context=compose_context, origin=UserRequest())
        with pytest.raises(BlobNotFoundError):
            await blob_service.get_blob(record.id, session_operation_context=compose_context)

    @pytest.mark.asyncio
    async def test_pending_proposal_retention_does_not_block_blob_finalization(
        self, blob_service, session_id, db_engine, compose_context
    ) -> None:
        run_id = UUID(
            await _seed_active_run(db_engine, session_id, session_operation_context=compose_context, source=_RUN_SOURCE, status="running")
        )
        execute = _execute_context(db_engine, session_id)
        record = reserve_output_blob(blob_service, session_id, run_id, execute, filename="pending-output.csv")
        content = b"ready\n1\n"
        Path(record.storage_path).write_bytes(content)
        now = datetime.now(UTC)
        with db_engine.begin() as conn:
            conn.execute(
                insert(composition_proposals_table).values(
                    id=str(uuid4()),
                    session_id=str(session_id),
                    tool_call_id="call_pending_finalize",
                    tool_name="set_pipeline",
                    status="pending",
                    summary="Retain pending output",
                    rationale="Server generated",
                    affects=["source"],
                    arguments_json={"source": {"blob_id": str(record.id)}},
                    arguments_redacted_json={"source": {"blob_id": str(record.id)}},
                    base_state_id=None,
                    committed_state_id=None,
                    audit_event_id=None,
                    created_at=now,
                    updated_at=now,
                )
            )

        result = await blob_service.finalize_run_output_blobs(run_id, success=True, session_operation_context=execute)
        assert [(finalized.id, finalized.status) for finalized in result.finalized] == [(record.id, "ready")]
        assert list(result.errors) == []

    @pytest.mark.asyncio
    async def test_delete_blob_rejects_when_active_run_linked(self, blob_service, session_id, db_engine, compose_context) -> None:
        """Active-run guard: cannot delete a blob that is evidence for a live run."""
        from elspeth.web.sessions.models import (
            blob_run_links_table,
            composition_states_table,
            runs_table,
        )

        record = await blob_service.create_blob(
            session_id=session_id,
            filename="evidence.csv",
            content=b"important",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )

        # Insert a composition state (runs FK to composition_states)
        state_id = str(uuid4())
        session_id_str = str(session_id)
        run_id = str(uuid4())

        with db_engine.begin() as conn:
            conn.execute(
                composition_states_table.insert().values(
                    id=state_id,
                    session_id=session_id_str,
                    version=1,
                    is_valid=True,
                    # Plan §2294: every test-side direct composition_states
                    # insert must supply provenance after Task 3's CHECK
                    # constraint. ``session_seed`` is the broadened-semantics
                    # default for setup-only rows that don't model a real
                    # compose-loop transition.
                    provenance="session_seed",
                    created_at=datetime(2026, 1, 1, tzinfo=UTC),
                )
            )
            conn.execute(
                runs_table.insert().values(
                    id=run_id,
                    session_id=session_id_str,
                    state_id=state_id,
                    status="running",
                    started_at=datetime(2026, 1, 1, tzinfo=UTC),
                    rows_processed=0,
                    rows_failed=0,
                )
            )
            conn.execute(
                blob_run_links_table.insert().values(
                    blob_id=str(record.id),
                    run_id=run_id,
                    direction="input",
                )
            )

        with pytest.raises(BlobActiveRunError):
            await blob_service.delete_blob(record.id, session_operation_context=compose_context, origin=UserRequest())

    @pytest.mark.asyncio
    async def test_delete_blob_allows_when_completed_run_linked(self, blob_service, session_id, db_engine, compose_context) -> None:
        """Completed runs do not block deletion — evidence is already recorded."""
        from elspeth.web.sessions.models import (
            blob_run_links_table,
            composition_states_table,
            runs_table,
        )

        record = await blob_service.create_blob(
            session_id=session_id,
            filename="done.csv",
            content=b"finished",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )

        state_id = str(uuid4())
        session_id_str = str(session_id)
        run_id = str(uuid4())

        with db_engine.begin() as conn:
            conn.execute(
                composition_states_table.insert().values(
                    id=state_id,
                    session_id=session_id_str,
                    version=1,
                    is_valid=True,
                    # Plan §2294: every test-side direct composition_states
                    # insert must supply provenance after Task 3's CHECK
                    # constraint. ``session_seed`` is the broadened-semantics
                    # default for setup-only rows that don't model a real
                    # compose-loop transition.
                    provenance="session_seed",
                    created_at=datetime(2026, 1, 1, tzinfo=UTC),
                )
            )
            conn.execute(
                runs_table.insert().values(
                    id=run_id,
                    session_id=session_id_str,
                    state_id=state_id,
                    status="completed",
                    started_at=datetime(2026, 1, 1, tzinfo=UTC),
                    rows_processed=10,
                    rows_failed=0,
                )
            )
            conn.execute(
                blob_run_links_table.insert().values(
                    blob_id=str(record.id),
                    run_id=run_id,
                    direction="input",
                )
            )

        # Should succeed — completed run does not block deletion
        await blob_service.delete_blob(record.id, session_operation_context=compose_context, origin=UserRequest())

        with pytest.raises(BlobNotFoundError):
            await blob_service.get_blob(record.id, session_operation_context=compose_context)

    @pytest.mark.asyncio
    async def test_delete_blob_preserves_completed_inline_resolution_audit_rows(
        self, blob_service, session_id, db_engine, compose_context
    ) -> None:
        """Completed inline-content audit rows must not turn blob deletion into a 500."""
        from elspeth.web.sessions.models import (
            blob_inline_resolutions_table,
            blob_run_links_table,
            composition_states_table,
            runs_table,
        )

        record = await blob_service.create_blob(
            session_id=session_id,
            filename="prompt.txt",
            content=b"finished prompt",
            mime_type="text/plain",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )

        state_id = str(uuid4())
        session_id_str = str(session_id)
        run_id = str(uuid4())
        now = datetime(2026, 1, 1, tzinfo=UTC)

        with db_engine.begin() as conn:
            conn.execute(
                composition_states_table.insert().values(
                    id=state_id,
                    session_id=session_id_str,
                    version=1,
                    is_valid=True,
                    provenance="session_seed",
                    created_at=now,
                )
            )
            conn.execute(
                runs_table.insert().values(
                    id=run_id,
                    session_id=session_id_str,
                    state_id=state_id,
                    status="completed",
                    started_at=now,
                    rows_processed=10,
                    rows_failed=0,
                )
            )
            conn.execute(
                blob_run_links_table.insert().values(
                    blob_id=str(record.id),
                    run_id=run_id,
                    direction="input",
                )
            )
            conn.execute(
                blob_inline_resolutions_table.insert().values(
                    run_id=run_id,
                    attempt=1,
                    field_path="node:classify.options.system_prompt",
                    blob_id=str(record.id),
                    content_hash=record.content_hash,
                    byte_length=record.size_bytes,
                    mime_type=record.mime_type,
                    encoding="utf-8",
                    resolved_at=now,
                )
            )

        await blob_service.delete_blob(record.id, session_operation_context=compose_context, origin=UserRequest())

        with db_engine.connect() as conn:
            rows = conn.execute(select(blob_inline_resolutions_table)).fetchall()

        assert len(rows) == 1
        assert rows[0].blob_id == str(record.id)
        with pytest.raises(BlobNotFoundError):
            await blob_service.get_blob(record.id, session_operation_context=compose_context)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "validation_errors", [None, (), (CompositionValidationError(message="diagnostic", error_code="known", component="source"),)]
    )
    async def test_delete_blob_rejects_when_active_run_exists_without_link(
        self, blob_service, session_id, db_engine, compose_context, validation_errors
    ) -> None:
        """Pre-link window: active run exists but blob_run_links row hasn't been created yet.

        _execute_locked() creates the run record before link_blob_to_run()
        inserts the link row.  During that gap, the explicit-link guard sees
        nothing.  The composition-state guard must block deletion because
        the run's source references this blob via blob_ref.
        """
        record = await blob_service.create_blob(
            session_id=session_id,
            filename="pre-link.csv",
            content=b"important",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )

        # Source references this blob via blob_ref — the run is about to link
        # it once link_blob_to_run() fires. Deliberately NO blob_run_links row,
        # so this pins the composition-state guard rather than the
        # explicit-link guard that would short-circuit it.
        await _seed_active_run(
            db_engine,
            session_id,
            session_operation_context=compose_context,
            validation_errors=validation_errors,
            source={
                "plugin": "csv",
                "on_success": "output",
                "on_validation_failure": "quarantine",
                "options": {"blob_ref": str(record.id), "path": str(record.storage_path)},
            },
        )

        with pytest.raises(BlobActiveRunError):
            await blob_service.delete_blob(record.id, session_operation_context=compose_context, origin=UserRequest())

        # Composite fork cleanup owns a separate locked deletion path. Exercise
        # its actual SQL join as well as the ordinary repository-backed delete.
        with db_engine.begin() as conn:
            row = conn.execute(select(blobs_table).where(blobs_table.c.id == str(record.id))).one()
            with pytest.raises(BlobActiveRunError):
                blob_service._delete_fork_blob_row_locked(conn, row=row, blob_id_str=str(record.id))

    @pytest.mark.asyncio
    @pytest.mark.parametrize("key", ["blob_ref", "blob_id"])
    async def test_delete_blob_rejects_when_active_run_references_blob_in_upper_case(
        self, blob_service, session_id, db_engine, compose_context, key: str
    ) -> None:
        """The composition-state guard compares blob ids by UUID identity, not spelling.

        The binding contract admits ``[0-9a-fA-F]`` hyphenated markers and binds
        them through ``UUID(...)``, so an upper-case ``blob_ref`` (or a
        ``blob_id`` custody key) names the SAME blob the store recorded in lower
        case; a spelling comparison read it as unbound and let the delete through
        (elspeth-f123a7b3d2).
        """
        record = await blob_service.create_blob(
            session_id=session_id,
            filename="upper.csv",
            content=b"important",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        upper = str(record.id).upper()
        assert upper != str(record.id)
        # A top-level source ``blob_ref`` is a web-only option key the lowering
        # strips before the guard walks the run's pipeline dict; the id the
        # walker must recognise is the NESTED one — an inline-content marker
        # under a transform option, or a ``blob_id`` custody key.
        marker: dict[str, object] = (
            {"blob_ref": upper, "mode": "inline_content", "sha256": record.content_hash} if key == "blob_ref" else {"blob_id": upper}
        )

        await _seed_active_run(
            db_engine,
            session_id,
            session_operation_context=compose_context,
            source={
                "plugin": "csv",
                "on_success": "classify",
                "on_validation_failure": "quarantine",
                "options": {"path": "/data/external/other.csv"},
            },
            nodes=[
                {
                    "id": "classify",
                    "node_type": "transform",
                    "plugin": "llm",
                    "input": "source_out",
                    "on_success": "output",
                    "on_error": "discard",
                    "options": {"system_prompt": marker},
                }
            ],
        )

        with pytest.raises(BlobActiveRunError):
            await blob_service.delete_blob(record.id, session_operation_context=compose_context, origin=UserRequest())
        assert Path(record.storage_path).exists()

    @pytest.mark.asyncio
    async def test_delete_blob_allows_when_active_run_uses_different_source(
        self, blob_service, session_id, db_engine, compose_context
    ) -> None:
        """Active run using source.path (no blob_ref) must not block unrelated blob deletion.

        Regression test: the original session-level guard blocked ALL blobs
        when ANY run was active, even if that run used a file-path source
        with no blob_ref.  The scoped guard checks the composition state's
        source.options.blob_ref and only blocks if it matches this blob.
        """
        record = await blob_service.create_blob(
            session_id=session_id,
            filename="unrelated.csv",
            content=b"not used by run",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )

        # Source uses a file path, NOT blob_ref — the run is unrelated to the
        # blob being deleted.
        await _seed_active_run(
            db_engine,
            session_id,
            session_operation_context=compose_context,
            source={
                "plugin": "csv",
                "on_success": "output",
                "on_validation_failure": "quarantine",
                "options": {"path": "/data/external/other.csv"},
            },
        )

        # Should succeed — active run does not reference this blob
        await blob_service.delete_blob(record.id, session_operation_context=compose_context, origin=UserRequest())

        with pytest.raises(BlobNotFoundError):
            await blob_service.get_blob(record.id, session_operation_context=compose_context)

    @pytest.mark.asyncio
    async def test_delete_blob_rejects_when_transform_option_references_blob(
        self, blob_service, session_id, db_engine, compose_context
    ) -> None:
        """Pre-link guard walks canonical pipeline sections beyond source.options."""

        record = await blob_service.create_blob(
            session_id=session_id,
            filename="prompt.txt",
            content=b"Classify the row.",
            mime_type="text/plain",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )

        await _seed_active_run(
            db_engine,
            session_id,
            session_operation_context=compose_context,
            source={
                "plugin": "csv",
                "on_success": "classify",
                "on_validation_failure": "quarantine",
                "options": {"path": "/data/external/other.csv"},
            },
            nodes=[
                {
                    "id": "classify",
                    "node_type": "transform",
                    "plugin": "llm",
                    "input": "source_out",
                    "on_success": "output",
                    "on_error": "discard",
                    "options": {
                        "system_prompt": {
                            "blob_ref": str(record.id),
                            "mode": "inline_content",
                            "sha256": record.content_hash,
                        }
                    },
                }
            ],
        )

        with pytest.raises(BlobActiveRunError):
            await blob_service.delete_blob(record.id, session_operation_context=compose_context, origin=UserRequest())

    @pytest.mark.asyncio
    async def test_delete_blob_rejects_when_active_run_path_matches_storage(
        self, blob_service, session_id, db_engine, compose_context
    ) -> None:
        """Active run using source.path matching this blob's storage_path must block.

        A run can read a blob's backing file via plain set_source with
        options.path (no blob_ref).  The guard must check path/file matches
        in addition to blob_ref.
        """
        record = await blob_service.create_blob(
            session_id=session_id,
            filename="path-backed.csv",
            content=b"path match",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )

        # Source references this blob via path, NOT blob_ref.
        await _seed_active_run(
            db_engine,
            session_id,
            session_operation_context=compose_context,
            source={
                "plugin": "csv",
                "on_success": "output",
                "on_validation_failure": "quarantine",
                "options": {"path": record.storage_path},
            },
        )

        with pytest.raises(BlobActiveRunError):
            await blob_service.delete_blob(record.id, session_operation_context=compose_context, origin=UserRequest())

    @pytest.mark.asyncio
    async def test_delete_blob_allows_when_completed_run_exists_without_link(
        self, blob_service, session_id, db_engine, compose_context
    ) -> None:
        """Completed runs (without link row) must not block deletion."""
        from elspeth.web.sessions.models import (
            composition_states_table,
            runs_table,
        )

        record = await blob_service.create_blob(
            session_id=session_id,
            filename="completed-no-link.csv",
            content=b"done",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )

        state_id = str(uuid4())
        session_id_str = str(session_id)
        run_id = str(uuid4())

        with db_engine.begin() as conn:
            conn.execute(
                composition_states_table.insert().values(
                    id=state_id,
                    session_id=session_id_str,
                    version=1,
                    is_valid=True,
                    # Plan §2294: every test-side direct composition_states
                    # insert must supply provenance after Task 3's CHECK
                    # constraint. ``session_seed`` is the broadened-semantics
                    # default for setup-only rows that don't model a real
                    # compose-loop transition.
                    provenance="session_seed",
                    created_at=datetime(2026, 1, 1, tzinfo=UTC),
                )
            )
            conn.execute(
                runs_table.insert().values(
                    id=run_id,
                    session_id=session_id_str,
                    state_id=state_id,
                    status="completed",
                    started_at=datetime(2026, 1, 1, tzinfo=UTC),
                    rows_processed=0,
                    rows_failed=0,
                )
            )

        # Should succeed — completed run does not block deletion
        await blob_service.delete_blob(record.id, session_operation_context=compose_context, origin=UserRequest())

        with pytest.raises(BlobNotFoundError):
            await blob_service.get_blob(record.id, session_operation_context=compose_context)

    @pytest.mark.asyncio
    async def test_delete_blob_rejects_a_blob_the_real_writer_referenced_from_a_source(
        self, blob_service, session_id, db_engine, compose_context
    ) -> None:
        """The active-run guard must read the shape production actually writes.

        Every other test in this class hand-seeds ``composition_states`` with a
        populated ``source`` column holding a bare (un-enveloped) mapping. No
        production writer has emitted that shape since ``f0fd36087`` (2026-05):
        ``save_composition_state`` folds ``source`` into ``sources`` and stores
        every JSON column wrapped as ``{"_version": 1, "data": ...}``. Those
        tests therefore pass against a row the database never contains, which
        is how ``elspeth-3db5745ba7`` stayed green while production 500'd.

        This test seeds through the real writer, so it is sensitive to both
        halves of that defect, which fail in OPPOSITE directions:

        * **Prong 1, fail-closed.** Passing the enveloped columns straight into
          ``CompositionStateRecord`` makes ``pipeline_dict_from_record`` index a
          ``{"_version": ...}`` dict — ``TypeError: string indices must be
          integers``, surfacing as a 500 on every delete/replace under a
          pending or running run.
        * **Prong 2, fail-open.** ``_ACTIVE_RUN_COMPOSITION_COLUMNS`` selected
          ``source`` (always NULL) and never selected ``sources`` (the real
          payload), so once prong 1 stops raising, the guard walks a
          source-less pipeline dict, ``_composition_references_blob`` returns
          ``False``, and a blob referenced *only* from a source's options is
          DELETED under an active run.

        Repairing prong 1 alone therefore downgrades loud-wrong to
        silently-wrong. This test fails in both of those states and passes only
        when both are fixed: unrepaired it raises ``TypeError`` instead of
        ``BlobActiveRunError``; prong-1-only it raises nothing at all and the
        blob is gone.
        """
        from elspeth.web.sessions.models import composition_states_table, runs_table
        from elspeth.web.sessions.protocol import CompositionStateData
        from elspeth.web.sessions.service import SessionServiceImpl
        from elspeth.web.sessions.telemetry import build_sessions_telemetry

        record = await blob_service.create_blob(
            session_id=session_id,
            filename="real-writer.csv",
            content=b"important",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )

        sessions = SessionServiceImpl(
            db_engine,
            telemetry=build_sessions_telemetry(),
            log=structlog.get_logger("test"),
        )
        # The ``session_id`` fixture hand-inserts its row, so seed the durable
        # fence the returned context names rather than bypassing the writer's
        # session-operation verification.
        context = compose_context
        state = await sessions.save_composition_state(
            session_id,
            CompositionStateData(
                source={
                    "plugin": "csv",
                    "on_success": "output",
                    "on_validation_failure": "quarantine",
                    "options": {"blob_ref": str(record.id), "path": str(record.storage_path)},
                },
                nodes=[],
                edges=[],
                outputs=[],
                metadata_={"name": "Test", "description": ""},
                is_valid=True,
            ),
            provenance="session_seed",
            session_operation_context=context,
        )

        # NON-VACUITY PRECONDITION. Assert the writer really produced the shape
        # this test exists to exercise, so the test cannot quietly degrade into
        # yet another hand-seeded row that proves nothing.
        with db_engine.begin() as conn:
            stored = conn.execute(select(composition_states_table).where(composition_states_table.c.id == str(state.id))).first()
        assert stored is not None
        assert stored.source is None, "production writes the legacy singular `source` column as NULL; the guard must not read it"
        assert isinstance(stored.sources, dict) and stored.sources.get("_version") == 1, (
            f"production wraps `sources` in a _version envelope; got {stored.sources!r}"
        )
        assert str(record.id) in json.dumps(stored.sources), "the blob_ref must live inside the enveloped `sources` payload"

        with db_engine.begin() as conn:
            conn.execute(
                runs_table.insert().values(
                    id=str(uuid4()),
                    session_id=str(session_id),
                    state_id=str(state.id),
                    status="pending",
                    started_at=datetime(2026, 1, 1, tzinfo=UTC),
                    rows_processed=0,
                    rows_failed=0,
                )
            )
            # Deliberately NO blob_run_links row: this pins the composition-state
            # guard, not the explicit-link guard that would short-circuit it.

        with pytest.raises(BlobActiveRunError):
            await blob_service.delete_blob(record.id, session_operation_context=compose_context, origin=UserRequest())

        # The fail-open half, stated as an outcome rather than inferred from the
        # raise: a refused delete must leave the blob readable.
        assert await blob_service.get_blob(record.id, session_operation_context=compose_context) is not None


# ---------------------------------------------------------------------------
# finalize_blob — pending lifecycle transitions
# ---------------------------------------------------------------------------


class TestBlobQuota:
    """Per-session cumulative storage quota prevents unbounded disk growth."""

    def test_quota_lock_statement_serializes_session_writers_on_postgresql(self) -> None:
        """Quota writers must lock the session row on MVCC databases."""
        statement = blob_service_module._session_quota_lock_statement("session-1")

        compiled = str(statement.compile(dialect=postgresql.dialect()))

        assert "FROM sessions" in compiled
        assert "WHERE sessions.id = " in compiled
        assert "FOR UPDATE" in compiled

    @pytest.mark.asyncio
    async def test_create_blob_locks_session_before_quota_sum(self, db_engine, session_id, tmp_path, compose_context) -> None:
        """create_blob must serialize same-session quota writers before SUM+insert."""
        service = BlobServiceImpl(db_engine, tmp_path, max_storage_per_session=200)
        statements: list[tuple[object, str]] = []
        quota_sums = 0

        @event.listens_for(db_engine, "before_execute")
        def record_quota_order(conn, clauseelement, multiparams, params, execution_options) -> None:
            nonlocal quota_sums
            sql = str(clauseelement.compile(dialect=postgresql.dialect()))
            if "sum(blobs.size_bytes)" in sql:
                quota_sums += 1
                assert any(
                    connection is conn and "FROM sessions" in statement and "FOR UPDATE" in statement
                    for connection, statement in statements
                ), "quota SUM must follow the session-row lock on the same transaction connection"
            statements.append((conn, sql))

        await service.create_blob(
            session_id=session_id,
            filename="serialized.csv",
            content=b"x" * 50,
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )

        assert quota_sums > 0, "the ordering oracle must observe a real quota SUM"

    @pytest.mark.asyncio
    async def test_quota_rejects_when_exceeded(self, db_engine, session_id, tmp_path, compose_context) -> None:
        """Upload that would exceed the session quota returns BlobQuotaExceededError."""
        from elspeth.web.blobs.protocol import BlobQuotaExceededError

        # Tiny quota: 100 bytes
        service = BlobServiceImpl(db_engine, tmp_path, max_storage_per_session=100)

        # First blob: 60 bytes — fits
        await service.create_blob(
            session_id=session_id,
            filename="a.csv",
            content=b"x" * 60,
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )

        # Second blob: 60 bytes — total would be 120 > 100
        with pytest.raises(BlobQuotaExceededError):
            await service.create_blob(
                session_id=session_id,
                filename="b.csv",
                content=b"x" * 60,
                mime_type="text/csv",
                created_by="user",
                session_operation_context=compose_context,
                origin=UserRequest(),
            )

    @pytest.mark.asyncio
    async def test_quota_allows_within_limit(self, db_engine, session_id, tmp_path, compose_context) -> None:
        """Uploads within the quota succeed."""
        service = BlobServiceImpl(db_engine, tmp_path, max_storage_per_session=200)

        await service.create_blob(
            session_id=session_id,
            filename="a.csv",
            content=b"x" * 90,
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        record = await service.create_blob(
            session_id=session_id,
            filename="b.csv",
            content=b"x" * 90,
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        assert record.status == "ready"


# ---------------------------------------------------------------------------
# inline custody — deterministic identity, recovery, and exactly-once quota
# ---------------------------------------------------------------------------


def _inline_custody_contract() -> tuple[type[object], object]:
    """Load the desired Task-2 contract inside the test for a clean RED."""
    contracts = importlib.import_module("elspeth.contracts.blobs")
    return contracts.InlineCustodyRequest, blob_service_module.inline_custody_blob_id


def _seed_custody_message(db_engine, session_id: UUID) -> str:
    message_id = str(uuid4())
    now = datetime.now(UTC)
    with db_engine.begin() as conn:
        conn.execute(
            insert(chat_messages_table).values(
                id=message_id,
                session_id=str(session_id),
                role="user",
                content="Create the inline source.",
                raw_content=None,
                tool_calls=None,
                tool_call_id=None,
                sequence_no=1,
                writer_principal="route_user_message",
                created_at=now,
                composition_state_id=None,
                parent_assistant_id=None,
            )
        )
    return message_id


def _custody_request(db_engine, session_id: UUID, *, content: bytes = b"value\n42\n", description: str | None = "candidate") -> object:
    request_type, _ = _inline_custody_contract()
    return request_type(
        session_id=session_id,
        filename="candidate.csv",
        content=content,
        mime_type="text/csv",
        source_description=description,
        creation_modality=CreationModality.VERBATIM,
        created_from_message_id=_seed_custody_message(db_engine, session_id),
        creating_model_identifier=None,
        creating_model_version=None,
        creating_provider=None,
        creating_composer_skill_hash=None,
        creating_arguments_hash=None,
    )


def _assert_live_custody_publication(db_engine, staged: blob_service_module.StagedInlineCustody, content: bytes) -> None:
    record = staged.record
    with db_engine.begin() as conn:
        conn.execute(
            insert(blobs_table).values(asdict(record) | {"id": str(record.id), "session_id": str(record.session_id), "status": "ready"})
        )
    publication = staged.publication
    assert not publication.storage.exists()
    assert publication.staging.read_bytes() == content
    blob_service_module.publish_inline_custody_publication(db_engine, publication)
    assert publication.storage.is_file()
    assert publication.storage.read_bytes() == content
    assert not publication.staging.exists()


def _custody_process(
    database_url: str,
    data_dir: str,
    request_fields: dict[str, object],
    start_event: object,
    result_queue: object,
    operation_context: SessionOperationContext,
    origin: ComposerToolCall,
) -> None:
    """Spawn-safe worker proving PostgreSQL exclusion crosses processes."""
    from tests.helpers.child_executor_lifecycle import child_executor_lifecycle

    try:
        with child_executor_lifecycle():
            engine = create_session_engine(database_url)
            try:
                request_type, _ = _inline_custody_contract()
                normalized_fields = dict(request_fields)
                normalized_fields["session_id"] = UUID(str(request_fields["session_id"]))
                normalized_fields["creation_modality"] = CreationModality(str(request_fields["creation_modality"]))
                request = request_type(**normalized_fields)
                if not start_event.wait(timeout=60):  # type: ignore[attr-defined]
                    raise RuntimeError("PostgreSQL custody process start barrier timed out")
                record = asyncio.run(
                    BlobServiceImpl(engine, Path(data_dir), max_storage_per_session=100).reserve_inline_custody(
                        request,
                        origin=origin,
                        effect_arguments=EffectArgumentsDigest(stable_hash({"source": {"blob_id": str(inline_custody_blob_id(request))}})),
                        session_operation_context=operation_context,
                    )
                )
            finally:
                engine.dispose()
        result_queue.put(("ok", str(record.id)))  # type: ignore[attr-defined]
    except BaseException as exc:
        result_queue.put(("error", type(exc).__name__, str(exc)))  # type: ignore[attr-defined]


def _assert_left(left: Mapping[str, Exception], session_id: UUID, error_type: type[Exception], message: str) -> None:
    """The start left this session's files alone, for this reason."""
    ((name, failure),) = left.items()
    assert (name, type(failure)) == (str(session_id), error_type)
    assert message in str(failure)


class TestInlineCustodyStartupReconciliation:
    def test_startup_rejects_symbolic_link_custody_root(self, db_engine, session_id: UUID, tmp_path: Path) -> None:
        outside_root = tmp_path / "outside-blobs"
        outside_session = outside_root / str(session_id)
        outside_session.mkdir(parents=True)
        storage = outside_session / f"{uuid4()}_rolled-back.csv"
        staging = blob_service_module.inline_custody_staging_path(storage)
        staging.write_bytes(b"external-inline-content\n")
        (tmp_path / "blobs").symlink_to(outside_root, target_is_directory=True)

        with pytest.raises(AuditIntegrityError, match="custody root is not a stable directory"):
            blob_service_module.reconcile_inline_custody_publications(db_engine, tmp_path)

        assert staging.read_bytes() == b"external-inline-content\n"

    def test_startup_leaves_session_directory_swapped_to_symlink_after_listing(
        self,
        db_engine,
        session_id: UUID,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        custody_root = tmp_path.resolve() / "blobs"
        session_dir = custody_root / str(session_id)
        session_dir.mkdir(parents=True)
        parked_session = custody_root / f"{session_id}.parked"
        outside_session = tmp_path / "outside-session"
        outside_session.mkdir()
        outside_storage = outside_session / f"{uuid4()}_rolled-back.csv"
        outside_staging = blob_service_module.inline_custody_staging_path(outside_storage)
        outside_temp = outside_staging.with_name(f".{outside_staging.name}.custody.tmp")
        outside_temp.write_bytes(b"external-inline-content\n")
        original_lock = blob_service_module._blob_custody_session_lock
        swapped = False

        @contextlib.contextmanager
        def _swap_before_lock(engine, locked_session_id: str):
            nonlocal swapped
            if not swapped and locked_session_id == str(session_id):
                swapped = True
                session_dir.rename(parked_session)
                session_dir.symlink_to(outside_session, target_is_directory=True)
                entered()
            with original_lock(engine, locked_session_id) as connection:
                yield connection

        monkeypatch.setattr(blob_service_module, "_blob_custody_session_lock", _swap_before_lock)

        with require_stage_entry() as entered:
            left = blob_service_module.reconcile_inline_custody_publications(db_engine, tmp_path)
        _assert_left(left, session_id, AuditIntegrityError, "session directory is not stable")

        assert outside_temp.read_bytes() == b"external-inline-content\n"

    @pytest.mark.parametrize("lost", ["custody connection", "blob root"])
    def test_startup_stops_when_no_one_session_is_damaged(
        self, db_engine, session_id: UUID, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lost: str
    ) -> None:
        custody_root = tmp_path.resolve() / "blobs"
        session_dir = custody_root / str(session_id)
        session_dir.mkdir(parents=True)
        staging = blob_service_module.inline_custody_staging_path(session_dir / f"{uuid4()}_rolled-back.csv")
        staging.write_bytes(b"staged-inline-content\n")
        kept = staging
        if lost == "blob root":
            kept = tmp_path / "parked" / str(session_id) / staging.name

        @contextlib.contextmanager
        def _losing_lock(engine, _session_id: str):
            if lost == "blob root":
                custody_root.rename(tmp_path / "parked")
                custody_root.mkdir()
                yield None
                return
            with engine.connect() as connection:
                connection.close()
                yield connection

        monkeypatch.setattr(blob_service_module, "_blob_custody_session_lock", _losing_lock)
        refusal = {"custody connection": "without its custody lock", "blob root": "custody root changed"}[lost]
        with pytest.raises(AuditIntegrityError, match=refusal):
            blob_service_module.reconcile_inline_custody_publications(db_engine, tmp_path)

        assert kept.read_bytes() == b"staged-inline-content\n"

    @pytest.mark.asyncio
    async def test_startup_promotes_committed_stage_and_removes_rowless_stage(
        self,
        db_engine,
        session_id: UUID,
        tmp_path: Path,
        compose_context,
    ) -> None:
        service = BlobServiceImpl(db_engine, tmp_path)
        content = b"committed-before-inline-publication\n"
        record = await service.create_blob(
            session_id=session_id,
            filename="committed.csv",
            content=content,
            mime_type="text/csv",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        storage = Path(record.storage_path)
        staging = blob_service_module.inline_custody_staging_path(storage)
        storage.rename(staging)

        orphan_storage = storage.parent / f"{uuid4()}_rolled-back.csv"
        orphan_staging = blob_service_module.inline_custody_staging_path(orphan_storage)
        orphan_staging.write_bytes(b"rolled-back-inline-content\n")

        assert blob_service_module.reconcile_inline_custody_publications(db_engine, tmp_path) == {}

        assert storage.read_bytes() == content
        assert not staging.exists()
        assert not orphan_storage.exists()
        assert not orphan_staging.exists()

    @pytest.mark.asyncio
    async def test_live_publication_rejects_symbolic_link_stage(
        self,
        db_engine,
        session_id: UUID,
        tmp_path: Path,
        compose_context,
    ) -> None:
        service = BlobServiceImpl(db_engine, tmp_path)
        content = b"committed-inline-content\n"
        record = await service.create_blob(
            session_id=session_id,
            filename="committed.csv",
            content=content,
            mime_type="text/csv",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        storage = Path(record.storage_path)
        storage.unlink()
        outside = tmp_path / "outside-inline-content.csv"
        outside.write_bytes(content)
        staging = blob_service_module.inline_custody_staging_path(storage)
        staging.symlink_to(outside)
        publication = blob_service_module.InlineCustodyPublication(
            session_id=str(session_id),
            blob_id=str(record.id),
            storage=storage,
            staging=staging,
            expected_hash=record.content_hash,
            cleanup_after_rollback=False,
        )

        with pytest.raises(AuditIntegrityError, match="regular file"):
            blob_service_module.publish_inline_custody_publication(db_engine, publication)

        assert outside.read_bytes() == content
        assert staging.is_symlink()
        assert not storage.exists()

    @pytest.mark.asyncio
    async def test_startup_leaves_symbolic_link_canonical_storage(
        self,
        db_engine,
        session_id: UUID,
        tmp_path: Path,
        compose_context,
    ) -> None:
        service = BlobServiceImpl(db_engine, tmp_path)
        content = b"committed-inline-content\n"
        record = await service.create_blob(
            session_id=session_id,
            filename="committed.csv",
            content=content,
            mime_type="text/csv",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        storage = Path(record.storage_path)
        storage.unlink()
        outside = tmp_path / "outside-canonical-content.csv"
        outside.write_bytes(content)
        storage.symlink_to(outside)
        staging = blob_service_module.inline_custody_staging_path(storage)
        staging.write_bytes(content)

        left = blob_service_module.reconcile_inline_custody_publications(db_engine, tmp_path)
        _assert_left(left, session_id, AuditIntegrityError, "regular file")

        assert outside.read_bytes() == content
        assert storage.is_symlink()
        assert staging.exists()

    def test_startup_removes_rowless_atomic_stage_temp(self, db_engine, session_id: UUID, tmp_path: Path) -> None:
        session_dir = tmp_path.resolve() / "blobs" / str(session_id)
        session_dir.mkdir(parents=True)
        storage = session_dir / f"{uuid4()}_rolled-back.csv"
        staging = blob_service_module.inline_custody_staging_path(storage)
        atomic_temp = staging.with_name(f".{staging.name}.custody.tmp")
        atomic_temp.write_bytes(b"partial-inline-content\n")

        assert blob_service_module.reconcile_inline_custody_publications(db_engine, tmp_path) == {}

        assert not atomic_temp.exists()

    @pytest.mark.asyncio
    async def test_startup_never_promotes_atomic_temp_for_ready_row(
        self,
        db_engine,
        session_id: UUID,
        tmp_path: Path,
        compose_context,
    ) -> None:
        service = BlobServiceImpl(db_engine, tmp_path)
        content = b"committed-inline-content\n"
        record = await service.create_blob(
            session_id=session_id,
            filename="committed.csv",
            content=content,
            mime_type="text/csv",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        storage = Path(record.storage_path)
        staging = blob_service_module.inline_custody_staging_path(storage)
        atomic_temp = staging.with_name(f".{staging.name}.custody.tmp")
        storage.rename(atomic_temp)

        left = blob_service_module.reconcile_inline_custody_publications(db_engine, tmp_path)
        _assert_left(left, session_id, BlobContentMissingError, "")

        assert not storage.exists()
        assert not atomic_temp.exists()

    @pytest.mark.asyncio
    async def test_startup_leaves_stage_of_row_with_different_filename(
        self,
        db_engine,
        session_id: UUID,
        tmp_path: Path,
        compose_context,
    ) -> None:
        service = BlobServiceImpl(db_engine, tmp_path)
        content = b"committed-inline-content\n"
        record = await service.create_blob(
            session_id=session_id,
            filename="committed.csv",
            content=content,
            mime_type="text/csv",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        storage = Path(record.storage_path)
        staging = blob_service_module.inline_custody_staging_path(storage)
        storage.rename(staging)
        tampered_storage = storage.with_name(f"{record.id}_different.csv")
        with db_engine.begin() as conn:
            conn.execute(blobs_table.update().where(blobs_table.c.id == str(record.id)).values(storage_path=str(tampered_storage)))

        left = blob_service_module.reconcile_inline_custody_publications(db_engine, tmp_path)
        _assert_left(left, session_id, AuditIntegrityError, "does not match its committed row")

        assert staging.read_bytes() == content
        assert not storage.exists()
        assert not tampered_storage.exists()

    @pytest.mark.asyncio
    async def test_startup_inspects_stage_only_while_holding_session_custody_lock(
        self,
        db_engine,
        session_id: UUID,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        compose_context,
    ) -> None:
        service = BlobServiceImpl(db_engine, tmp_path)
        record = await service.create_blob(
            session_id=session_id,
            filename="committed.csv",
            content=b"committed-inline-content\n",
            mime_type="text/csv",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        storage = Path(record.storage_path)
        staging = blob_service_module.inline_custody_staging_path(storage)
        storage.rename(staging)
        original_lock = blob_service_module._blob_custody_session_lock
        held_by_thread: set[int] = set()

        @contextlib.contextmanager
        def _tracked_lock(engine, locked_session_id: str):
            with original_lock(engine, locked_session_id) as connection:
                thread_id = threading.get_ident()
                held_by_thread.add(thread_id)
                try:
                    yield connection
                finally:
                    held_by_thread.remove(thread_id)

        original_file_check = blob_service_module._regular_custody_file_exists

        def _assert_locked_before_stage_inspection(path: Path, *, directory_fd: int | None = None) -> bool:
            if path == staging and threading.get_ident() not in held_by_thread:
                raise AssertionError("inline stage inspected outside the session custody lock")
            return original_file_check(path, directory_fd=directory_fd)

        monkeypatch.setattr(blob_service_module, "_blob_custody_session_lock", _tracked_lock)
        monkeypatch.setattr(blob_service_module, "_regular_custody_file_exists", _assert_locked_before_stage_inspection)

        assert blob_service_module.reconcile_inline_custody_publications(db_engine, tmp_path) == {}

        assert storage.read_bytes() == b"committed-inline-content\n"
        assert not staging.exists()

    @pytest.mark.asyncio
    async def test_concurrent_startup_reconcilers_share_one_stage_outcome(
        self,
        db_engine,
        session_id: UUID,
        tmp_path: Path,
        compose_context,
    ) -> None:
        from concurrent.futures import ThreadPoolExecutor

        service = BlobServiceImpl(db_engine, tmp_path)
        content = b"committed-inline-content\n"
        record = await service.create_blob(
            session_id=session_id,
            filename="committed.csv",
            content=content,
            mime_type="text/csv",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        storage = Path(record.storage_path)
        staging = blob_service_module.inline_custody_staging_path(storage)
        storage.rename(staging)
        start = threading.Barrier(2)

        def _reconcile() -> None:
            start.wait(timeout=60)
            assert blob_service_module.reconcile_inline_custody_publications(db_engine, tmp_path) == {}

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(_reconcile) for _ in range(2)]
            for future in futures:
                future.result(timeout=90)

        assert storage.read_bytes() == content
        assert not staging.exists()

    @pytest.mark.parametrize("raw_filename", ["a" * 200, "é" * 100])
    def test_inline_stage_name_fits_for_maximum_valid_filename(self, tmp_path: Path, raw_filename: str) -> None:
        filename = sanitize_filename(raw_filename)
        storage = tmp_path / f"{uuid4()}_{filename}"
        staging = blob_service_module.inline_custody_staging_path(storage)

        blob_service_module._atomic_write_blob(staging, b"bounded-stage-name\n")

        assert staging.read_bytes() == b"bounded-stage-name\n"
        assert len(os.fsencode(staging.name)) <= os.pathconf(staging.parent, "PC_NAME_MAX")

    def test_startup_leaves_malformed_inline_stage_identity(self, db_engine, session_id: UUID, tmp_path: Path) -> None:
        session_dir = tmp_path.resolve() / "blobs" / str(session_id)
        session_dir.mkdir(parents=True)
        malformed = session_dir / ".not-a-uuid.inline-custody-staged"
        malformed.write_bytes(b"unbound-inline-content\n")

        left = blob_service_module.reconcile_inline_custody_publications(db_engine, tmp_path)
        _assert_left(left, session_id, AuditIntegrityError, "invalid blob identity")

        assert malformed.exists()

    def test_candidate_replacement_during_hashing_fails_closed(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        candidate = tmp_path / "candidate"
        candidate.write_bytes(b"a" * 8192)
        replacement = tmp_path / "replacement"
        replacement.write_bytes(b"b" * 8192)
        monkeypatch.setattr(blob_service_module, "_STREAM_CHUNK_BYTES", 4096)
        real_read = blob_service_module.os.read
        replaced = False

        def _replace_after_first_read(descriptor: int, size: int) -> bytes:
            nonlocal replaced
            chunk = real_read(descriptor, size)
            if not replaced:
                replaced = True
                os.replace(replacement, candidate)
                entered()
            return chunk

        monkeypatch.setattr(blob_service_module.os, "read", _replace_after_first_read)

        with require_stage_entry() as entered, pytest.raises(AuditIntegrityError, match="changed while hashing"):
            blob_service_module._content_hash_from_file(candidate)


class TestInlineCustody:
    @pytest.fixture(autouse=True)
    def _operation(self, compose_context: SessionOperationContext) -> None:
        # Import the shared driver before fault injection replaces its writer
        # dependency; a lazy import during a patch would retain the test fake.
        importlib.import_module("elspeth.web.blobs.replacement")
        self._operation_context = compose_context

    @pytest.mark.asyncio
    async def test_nonidempotent_duplicate_does_not_delete_existing_ready_file(
        self,
        db_engine,
        session_id: UUID,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        compose_context,
    ) -> None:
        service = BlobServiceImpl(db_engine, tmp_path, max_storage_per_session=100)
        fixed_blob_id = uuid4()
        monkeypatch.setattr(blob_service_module, "uuid4", lambda: fixed_blob_id)

        winner = await service.create_blob(
            session_id=session_id,
            filename="winner.csv",
            content=b"value\n42\n",
            mime_type="text/csv",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )

        with pytest.raises(AuditIntegrityError, match="Unexpected duplicate blob id"):
            await service.create_blob(
                session_id=session_id,
                filename="winner.csv",
                content=b"value\n42\n",
                mime_type="text/csv",
                session_operation_context=compose_context,
                origin=UserRequest(),
            )

        assert Path(winner.storage_path).read_bytes() == b"value\n42\n"
        assert (await service.get_blob(fixed_blob_id, session_operation_context=compose_context)).status == "ready"

    @pytest.mark.asyncio
    async def test_nonidempotent_failure_preserves_preexisting_orphan_file(
        self,
        db_engine,
        session_id: UUID,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        compose_context,
    ) -> None:
        from elspeth.web.blobs.protocol import BlobIntegrityError

        service = BlobServiceImpl(db_engine, tmp_path, max_storage_per_session=100)
        fixed_blob_id = uuid4()
        monkeypatch.setattr(blob_service_module, "uuid4", lambda: fixed_blob_id)
        storage = tmp_path.resolve() / "blobs" / str(session_id) / f"{fixed_blob_id}_orphan.csv"
        storage.parent.mkdir(parents=True)
        storage.write_bytes(b"preexisting integrity evidence")

        with pytest.raises(BlobIntegrityError):
            await service.create_blob(
                session_id=session_id,
                filename="orphan.csv",
                content=b"new bytes",
                mime_type="text/csv",
                session_operation_context=compose_context,
                origin=UserRequest(),
            )

        assert storage.read_bytes() == b"preexisting integrity evidence"
        with db_engine.connect() as conn:
            assert conn.execute(select(func.count()).select_from(blobs_table)).scalar_one() == 0

    def test_atomic_write_fsyncs_parent_directory_after_replace(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        storage = tmp_path / "blobs" / "session" / "blob_candidate.csv"
        fsynced: list[Path] = []
        monkeypatch.setattr(
            blob_service_module,
            "_fsync_parent_directory",
            lambda path: fsynced.append(path),
            raising=False,
        )

        blob_service_module._atomic_write_blob(storage, b"value\n42\n")

        assert storage.read_bytes() == b"value\n42\n"
        assert fsynced == [storage.parent]

    def test_uuid5_identity_covers_every_authority_field_except_final_arguments_hash(
        self,
        db_engine,
        session_id: UUID,
    ) -> None:
        request_type, derive_blob_id = _inline_custody_contract()
        base = request_type(
            session_id=session_id,
            filename="candidate.csv",
            content=b"value\n42\n",
            mime_type="text/csv",
            source_description="candidate",
            creation_modality=CreationModality.LLM_GENERATED,
            created_from_message_id=_seed_custody_message(db_engine, session_id),
            creating_model_identifier="model-a",
            creating_model_version="version-a",
            creating_provider="provider-a",
            creating_composer_skill_hash="a" * 64,
            creating_arguments_hash="b" * 64,
        )
        baseline = derive_blob_id(base)
        second_session = uuid4()
        with db_engine.begin() as conn:
            conn.execute(
                sessions_table.insert().values(
                    id=str(second_session),
                    user_id="test-user",
                    auth_provider_type="local",
                    title="Second Session",
                    created_at=datetime.now(UTC),
                    updated_at=datetime.now(UTC),
                )
            )
        variants = (
            replace(base, session_id=second_session),
            replace(base, created_from_message_id=str(uuid4())),
            replace(base, content=b"value\n43\n"),
            replace(base, mime_type="text/plain"),
            replace(base, filename="different.csv"),
            replace(base, source_description="different purpose"),
            replace(base, creation_modality=CreationModality.DISAMBIGUATED),
            replace(base, creating_model_identifier="model-b"),
            replace(base, creating_model_version="version-b"),
            replace(base, creating_provider="provider-b"),
            replace(base, creating_composer_skill_hash="c" * 64),
        )

        assert all(derive_blob_id(variant) != baseline for variant in variants)
        assert derive_blob_id(replace(base, filename="nested/candidate.csv")) == baseline
        assert derive_blob_id(replace(base, creating_arguments_hash="d" * 64)) == baseline

    @pytest.mark.parametrize("field_name", ["creating_composer_skill_hash", "creating_arguments_hash"])
    @pytest.mark.parametrize("invalid_hash", ["A" * 64, "a" * 63, "g" * 64, ""])
    def test_custody_rejects_noncanonical_provenance_hashes_without_echoing_values(
        self,
        db_engine,
        session_id: UUID,
        field_name: str,
        invalid_hash: str,
    ) -> None:
        request_type, derive_blob_id = _inline_custody_contract()
        values = {
            "session_id": session_id,
            "filename": "candidate.csv",
            "content": b"value\n42\n",
            "mime_type": "text/csv",
            "source_description": "candidate",
            "creation_modality": CreationModality.LLM_GENERATED,
            "created_from_message_id": _seed_custody_message(db_engine, session_id),
            "creating_model_identifier": "model-a",
            "creating_model_version": "version-a",
            "creating_provider": "provider-a",
            "creating_composer_skill_hash": "a" * 64,
            "creating_arguments_hash": "b" * 64,
        }
        values[field_name] = invalid_hash

        with pytest.raises(AuditIntegrityError) as exc_info:
            derive_blob_id(request_type(**values))

        assert field_name in str(exc_info.value)
        if invalid_hash:
            assert invalid_hash not in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_retry_reuses_uuid5_blob_and_charges_quota_once(self, db_engine, session_id: UUID, tmp_path: Path) -> None:
        service = BlobServiceImpl(db_engine, tmp_path, max_storage_per_session=100)
        request = _custody_request(db_engine, session_id)

        first = await service.reserve_inline_custody(
            request,
            origin=composer_origin(db_engine, self._operation_context, "set_pipeline", request.created_from_message_id),
            effect_arguments=EffectArgumentsDigest(stable_hash({"source": {"blob_id": str(inline_custody_blob_id(request))}})),
            session_operation_context=self._operation_context,
        )
        retried = await service.reserve_inline_custody(
            request,
            origin=composer_origin(db_engine, self._operation_context, "set_pipeline", request.created_from_message_id),
            effect_arguments=EffectArgumentsDigest(stable_hash({"source": {"blob_id": str(inline_custody_blob_id(request))}})),
            session_operation_context=self._operation_context,
        )

        assert first == retried
        assert first.id.version == 5
        assert first.status == "ready"
        assert Path(first.storage_path).read_bytes() == request.content
        with db_engine.connect() as conn:
            rows = conn.execute(select(func.count()).select_from(blobs_table)).scalar_one()
            charged = conn.execute(
                select(func.coalesce(func.sum(blobs_table.c.size_bytes), 0)).where(blobs_table.c.session_id == str(session_id))
            ).scalar_one()
        assert rows == 1
        assert charged == len(request.content)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("db_engine", [pytest.param("file", id=pytest.HIDDEN_PARAM)], indirect=True)
    async def test_concurrent_retries_converge_on_one_ready_blob(self, db_engine, session_id: UUID, tmp_path: Path) -> None:
        service = BlobServiceImpl(db_engine, tmp_path, max_storage_per_session=100)
        request = _custody_request(db_engine, session_id)

        records = await asyncio.gather(
            *(
                service.reserve_inline_custody(
                    request,
                    origin=composer_origin(db_engine, self._operation_context, "set_pipeline", request.created_from_message_id),
                    effect_arguments=EffectArgumentsDigest(stable_hash({"source": {"blob_id": str(inline_custody_blob_id(request))}})),
                    session_operation_context=self._operation_context,
                )
                for _ in range(8)
            )
        )

        assert {record.id for record in records} == {records[0].id}
        assert all(record.status == "ready" for record in records)
        with db_engine.connect() as conn:
            assert conn.execute(select(func.count()).select_from(blobs_table)).scalar_one() == 1

    @pytest.mark.asyncio
    async def test_matching_pending_file_is_adopted_and_finalized(self, db_engine, session_id: UUID, tmp_path: Path) -> None:
        service = BlobServiceImpl(db_engine, tmp_path, max_storage_per_session=100)
        request = _custody_request(db_engine, session_id)
        _, derive_blob_id = _inline_custody_contract()
        blob_id = derive_blob_id(request)
        storage = tmp_path.resolve() / "blobs" / str(session_id) / f"{blob_id}_candidate.csv"
        storage.parent.mkdir(parents=True)
        storage.write_bytes(request.content)
        with db_engine.begin() as conn:
            conn.execute(
                insert(blobs_table).values(
                    id=str(blob_id),
                    session_id=str(session_id),
                    filename=request.filename,
                    mime_type=request.mime_type,
                    size_bytes=len(request.content),
                    content_hash=content_hash(request.content),
                    storage_path=str(storage),
                    created_at=datetime.now(UTC),
                    created_by="assistant",
                    source_description=request.source_description,
                    status="pending",
                    creation_modality=request.creation_modality.value,
                    created_from_message_id=request.created_from_message_id,
                    creating_model_identifier=None,
                    creating_model_version=None,
                    creating_provider=None,
                    creating_composer_skill_hash=None,
                    creating_arguments_hash=None,
                )
            )

        record = await service.reserve_inline_custody(
            request,
            origin=composer_origin(db_engine, self._operation_context, "set_pipeline", request.created_from_message_id),
            effect_arguments=EffectArgumentsDigest(stable_hash({"source": {"blob_id": str(inline_custody_blob_id(request))}})),
            session_operation_context=self._operation_context,
        )

        assert record.status == "ready"
        assert record.id == blob_id

    @pytest.mark.asyncio
    async def test_retry_reconciles_deterministic_and_legacy_stale_temp_files(
        self,
        db_engine,
        session_id: UUID,
        tmp_path: Path,
    ) -> None:
        service = BlobServiceImpl(db_engine, tmp_path, max_storage_per_session=100)
        request = _custody_request(db_engine, session_id)
        _, derive_blob_id = _inline_custody_contract()
        blob_id = derive_blob_id(request)
        storage = tmp_path.resolve() / "blobs" / str(session_id) / f"{blob_id}_candidate.csv"
        storage.parent.mkdir(parents=True)
        deterministic_temp = storage.with_name(f".{storage.name}.custody.tmp")
        legacy_temp = storage.with_name(f".{storage.name}.orphan.tmp")
        deterministic_temp.write_bytes(b"partial")
        legacy_temp.write_bytes(b"partial")

        record = await service.reserve_inline_custody(
            request,
            origin=composer_origin(db_engine, self._operation_context, "set_pipeline", request.created_from_message_id),
            effect_arguments=EffectArgumentsDigest(stable_hash({"source": {"blob_id": str(inline_custody_blob_id(request))}})),
            session_operation_context=self._operation_context,
        )

        assert record.status == "ready"
        assert storage.read_bytes() == request.content
        assert not deterministic_temp.exists()
        assert not legacy_temp.exists()

    @pytest.mark.asyncio
    async def test_delete_removes_reconcilable_temp_artifacts(self, db_engine, session_id: UUID, tmp_path: Path, compose_context) -> None:
        service = BlobServiceImpl(db_engine, tmp_path, max_storage_per_session=100)
        record = await service.create_blob(
            session_id=session_id,
            filename="candidate.csv",
            content=b"value\n42\n",
            mime_type="text/csv",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        storage = Path(record.storage_path)
        deterministic_temp = storage.with_name(f".{storage.name}.custody.tmp")
        deterministic_temp.write_bytes(b"partial")

        await service.delete_blob(record.id, session_operation_context=compose_context, origin=UserRequest())

        assert not storage.exists()
        assert not deterministic_temp.exists()

    @pytest.mark.asyncio
    async def test_mismatched_pending_file_fails_closed(self, db_engine, session_id: UUID, tmp_path: Path) -> None:
        from elspeth.web.blobs.protocol import BlobIntegrityError

        service = BlobServiceImpl(db_engine, tmp_path, max_storage_per_session=100)
        request = _custody_request(db_engine, session_id)
        _, derive_blob_id = _inline_custody_contract()
        blob_id = derive_blob_id(request)
        storage = tmp_path.resolve() / "blobs" / str(session_id) / f"{blob_id}_candidate.csv"
        storage.parent.mkdir(parents=True)
        storage.write_bytes(b"tampered")
        with db_engine.begin() as conn:
            conn.execute(
                insert(blobs_table).values(
                    id=str(blob_id),
                    session_id=str(session_id),
                    filename=request.filename,
                    mime_type=request.mime_type,
                    size_bytes=len(request.content),
                    content_hash=content_hash(request.content),
                    storage_path=str(storage),
                    created_at=datetime.now(UTC),
                    created_by="assistant",
                    source_description=request.source_description,
                    status="pending",
                    creation_modality=request.creation_modality.value,
                    created_from_message_id=request.created_from_message_id,
                    creating_model_identifier=None,
                    creating_model_version=None,
                    creating_provider=None,
                    creating_composer_skill_hash=None,
                    creating_arguments_hash=None,
                )
            )

        with pytest.raises(BlobIntegrityError):
            await service.reserve_inline_custody(
                request,
                origin=composer_origin(db_engine, self._operation_context, "set_pipeline", request.created_from_message_id),
                effect_arguments=EffectArgumentsDigest(stable_hash({"source": {"blob_id": str(inline_custody_blob_id(request))}})),
                session_operation_context=self._operation_context,
            )

        assert storage.read_bytes() == b"tampered"

    @pytest.mark.asyncio
    async def test_retry_recovers_orphan_file_after_interruption_before_row_finalization(
        self,
        db_engine,
        session_id: UUID,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        service = BlobServiceImpl(db_engine, tmp_path, max_storage_per_session=100)
        request = _custody_request(db_engine, session_id)
        _, derive_blob_id = _inline_custody_contract()
        blob_id = derive_blob_id(request)
        storage = tmp_path.resolve() / "blobs" / str(session_id) / f"{blob_id}_candidate.csv"
        original_write = blob_service_module._atomic_write_blob

        def _write_then_interrupt(path: Path, content: bytes, *, write_guard: Callable[[], None]) -> None:
            entered()
            original_write(path, content, write_guard=write_guard)
            raise RuntimeError("simulated interruption after file write")

        monkeypatch.setattr(blob_service_module, "_atomic_write_blob", _write_then_interrupt)
        with require_stage_entry() as entered, pytest.raises(RuntimeError, match="simulated interruption"):
            await service.reserve_inline_custody(
                request,
                origin=composer_origin(db_engine, self._operation_context, "set_pipeline", request.created_from_message_id),
                effect_arguments=EffectArgumentsDigest(stable_hash({"source": {"blob_id": str(inline_custody_blob_id(request))}})),
                session_operation_context=self._operation_context,
            )

        assert storage.read_bytes() == request.content
        with db_engine.connect() as conn:
            row = conn.execute(select(blobs_table)).one()
        assert row.status == "pending"

        monkeypatch.setattr(blob_service_module, "_atomic_write_blob", original_write)
        recovered = await service.reserve_inline_custody(
            request,
            origin=composer_origin(db_engine, self._operation_context, "set_pipeline", request.created_from_message_id),
            effect_arguments=EffectArgumentsDigest(stable_hash({"source": {"blob_id": str(inline_custody_blob_id(request))}})),
            session_operation_context=self._operation_context,
        )
        assert recovered.id == blob_id
        assert recovered.status == "ready"
        with db_engine.connect() as conn:
            assert conn.execute(select(func.count()).select_from(blobs_table)).scalar_one() == 1

    @pytest.mark.asyncio
    async def test_failed_file_write_leaves_durable_pending_reservation_for_retry(
        self,
        db_engine,
        session_id: UUID,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        service = BlobServiceImpl(db_engine, tmp_path, max_storage_per_session=100)
        request = _custody_request(db_engine, session_id)
        original_write = blob_service_module._atomic_write_blob

        def _interrupt_before_write(_path: Path, _content: bytes, *, write_guard: Callable[[], None]) -> None:
            entered()
            raise RuntimeError("simulated interruption before file write")

        monkeypatch.setattr(blob_service_module, "_atomic_write_blob", _interrupt_before_write)
        with require_stage_entry() as entered, pytest.raises(RuntimeError, match="before file write"):
            await service.reserve_inline_custody(
                request,
                origin=composer_origin(db_engine, self._operation_context, "set_pipeline", request.created_from_message_id),
                effect_arguments=EffectArgumentsDigest(stable_hash({"source": {"blob_id": str(inline_custody_blob_id(request))}})),
                session_operation_context=self._operation_context,
            )

        with db_engine.connect() as conn:
            row = conn.execute(select(blobs_table)).one()
        assert row.status == "pending"
        assert not Path(row.storage_path).exists()

        monkeypatch.setattr(blob_service_module, "_atomic_write_blob", original_write)
        recovered = await service.reserve_inline_custody(
            request,
            origin=composer_origin(db_engine, self._operation_context, "set_pipeline", request.created_from_message_id),
            effect_arguments=EffectArgumentsDigest(stable_hash({"source": {"blob_id": str(inline_custody_blob_id(request))}})),
            session_operation_context=self._operation_context,
        )
        assert recovered.status == "ready"
        assert Path(recovered.storage_path).read_bytes() == request.content
        with db_engine.connect() as conn:
            charged = conn.execute(
                select(func.coalesce(func.sum(blobs_table.c.size_bytes), 0)).where(blobs_table.c.session_id == str(session_id))
            ).scalar_one()
        assert charged == len(request.content)

    @pytest.mark.asyncio
    async def test_live_publication_discards_uncommitted_stage_for_existing_pending_row(
        self,
        db_engine,
        session_id: UUID,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        service = BlobServiceImpl(db_engine, tmp_path, max_storage_per_session=100)
        request = _custody_request(db_engine, session_id)
        original_write = blob_service_module._atomic_write_blob

        def _interrupt_before_write(_path: Path, _content: bytes, *, write_guard: Callable[[], None]) -> None:
            entered()
            raise RuntimeError("simulated interruption before file write")

        monkeypatch.setattr(blob_service_module, "_atomic_write_blob", _interrupt_before_write)
        with require_stage_entry() as entered, pytest.raises(RuntimeError, match="before file write"):
            await service.reserve_inline_custody(
                request,
                origin=composer_origin(db_engine, self._operation_context, "set_pipeline", request.created_from_message_id),
                effect_arguments=EffectArgumentsDigest(stable_hash({"source": {"blob_id": str(inline_custody_blob_id(request))}})),
                session_operation_context=self._operation_context,
            )
        monkeypatch.setattr(blob_service_module, "_atomic_write_blob", original_write)

        staged = blob_service_module.prepare_inline_custody_blob(data_dir=tmp_path, request=request, write_guard=lambda: None)
        publication = staged.publication
        assert publication.staging.exists()
        blob_service_module.publish_inline_custody_publication(db_engine, publication)

        assert not publication.staging.exists()
        with db_engine.connect() as conn:
            row = conn.execute(select(blobs_table)).one()
        assert row.status == "pending"

    @pytest.mark.asyncio
    async def test_startup_discards_uncommitted_stage_for_existing_pending_row(
        self,
        db_engine,
        session_id: UUID,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        service = BlobServiceImpl(db_engine, tmp_path, max_storage_per_session=100)
        request = _custody_request(db_engine, session_id)
        original_write = blob_service_module._atomic_write_blob

        def _interrupt_before_write(_path: Path, _content: bytes, *, write_guard: Callable[[], None]) -> None:
            entered()
            raise RuntimeError("simulated interruption before file write")

        monkeypatch.setattr(blob_service_module, "_atomic_write_blob", _interrupt_before_write)
        with require_stage_entry() as entered, pytest.raises(RuntimeError, match="before file write"):
            await service.reserve_inline_custody(
                request,
                origin=composer_origin(db_engine, self._operation_context, "set_pipeline", request.created_from_message_id),
                effect_arguments=EffectArgumentsDigest(stable_hash({"source": {"blob_id": str(inline_custody_blob_id(request))}})),
                session_operation_context=self._operation_context,
            )
        monkeypatch.setattr(blob_service_module, "_atomic_write_blob", original_write)

        staged = blob_service_module.prepare_inline_custody_blob(data_dir=tmp_path, request=request, write_guard=lambda: None)
        publication = staged.publication
        assert publication.staging.exists()
        assert blob_service_module.reconcile_inline_custody_publications(db_engine, tmp_path) == {}

        assert not publication.staging.exists()
        with db_engine.connect() as conn:
            row = conn.execute(select(blobs_table)).one()
        assert row.status == "pending"

    def test_live_staging_rejects_symbolic_link_custody_root(
        self,
        db_engine,
        session_id: UUID,
        tmp_path: Path,
    ) -> None:
        request = _custody_request(db_engine, session_id)
        outside_root = tmp_path / "outside-blobs"
        outside_root.mkdir()
        (tmp_path / "blobs").symlink_to(outside_root, target_is_directory=True)

        with pytest.raises(AuditIntegrityError, match="custody root is not a stable directory"):
            blob_service_module.prepare_inline_custody_blob(data_dir=tmp_path, request=request, write_guard=lambda: None)

        assert tuple(outside_root.rglob("*")) == ()

    @pytest.mark.asyncio
    async def test_live_publication_rejects_swapped_symbolic_link_custody_root(
        self,
        db_engine,
        session_id: UUID,
        tmp_path: Path,
    ) -> None:
        request = _custody_request(db_engine, session_id)
        service = BlobServiceImpl(db_engine, tmp_path, max_storage_per_session=100)
        ready = await service.reserve_inline_custody(
            request,
            origin=composer_origin(db_engine, self._operation_context, "set_pipeline", request.created_from_message_id),
            effect_arguments=EffectArgumentsDigest(stable_hash({"source": {"blob_id": str(inline_custody_blob_id(request))}})),
            session_operation_context=self._operation_context,
        )
        staged = blob_service_module.prepare_inline_custody_blob(data_dir=tmp_path, request=request, write_guard=lambda: None)
        assert ready.id == staged.record.id and ready.status == "ready"
        publication = staged.publication
        # Reconstruct the point after metadata commit and before stage promotion.
        publication.storage.rename(publication.staging)
        custody_root = tmp_path / "blobs"
        parked_root = tmp_path / "parked-blobs"
        custody_root.rename(parked_root)
        outside_root = tmp_path / "outside-blobs"
        outside_session = outside_root / str(session_id)
        outside_session.mkdir(parents=True)
        outside_staging = outside_session / publication.staging.name
        outside_staging.write_bytes(request.content)
        custody_root.symlink_to(outside_root, target_is_directory=True)

        with pytest.raises(AuditIntegrityError, match="custody root is not a stable directory"):
            blob_service_module.publish_inline_custody_publication(db_engine, publication)

        assert outside_staging.read_bytes() == request.content
        assert not (outside_session / publication.storage.name).exists()
        assert (parked_root / str(session_id) / publication.staging.name).read_bytes() == request.content

    def test_first_live_stage_durably_links_new_custody_directories_before_file(
        self,
        db_engine,
        session_id: UUID,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        request = _custody_request(db_engine, session_id)
        original_mkdir = blob_service_module.os.mkdir
        original_fsync = blob_service_module.os.fsync
        events: list[str] = []

        def _tracked_mkdir(path, mode=0o777, *, dir_fd=None):
            result = original_mkdir(path, mode=mode, dir_fd=dir_fd)
            if Path(path).name == "blobs":
                events.append("mkdir-root")
            elif path == str(session_id):
                events.append("mkdir-session")
            return result

        def _tracked_fsync(descriptor: int) -> None:
            opened_path = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
            if opened_path == tmp_path.resolve():
                events.append("fsync-data-dir")
            elif opened_path == tmp_path.resolve() / "blobs":
                events.append("fsync-custody-root")
            elif opened_path.name.endswith(".custody.tmp"):
                events.append("fsync-stage-file")
            original_fsync(descriptor)

        monkeypatch.setattr(blob_service_module.os, "mkdir", _tracked_mkdir)
        monkeypatch.setattr(blob_service_module.os, "fsync", _tracked_fsync)
        staged = blob_service_module.prepare_inline_custody_blob(data_dir=tmp_path, request=request, write_guard=lambda: None)

        assert events.index("mkdir-root") < events.index("fsync-data-dir")
        assert events.index("fsync-data-dir") < events.index("mkdir-session")
        assert events.index("mkdir-session") < events.index("fsync-custody-root")
        assert events.index("fsync-custody-root") < events.index("fsync-stage-file")
        _assert_live_custody_publication(db_engine, staged, request.content)

    @pytest.mark.parametrize("failure_target", ["data-dir", "custody-root"])
    def test_live_stage_retries_unproven_parent_directory_fsync(
        self,
        db_engine,
        session_id: UUID,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        failure_target: str,
    ) -> None:
        request = _custody_request(db_engine, session_id)
        original_fsync = blob_service_module.os.fsync
        target_path = tmp_path.resolve() if failure_target == "data-dir" else tmp_path.resolve() / "blobs"
        failed_once = False
        target_events: list[str] = []

        def _fail_target_once(descriptor: int) -> None:
            nonlocal failed_once
            opened_path = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
            if opened_path == target_path:
                if not failed_once:
                    failed_once = True
                    target_events.append("failed")
                    raise OSError(f"simulated {failure_target} fsync failure")
                target_events.append("succeeded")
            original_fsync(descriptor)

        monkeypatch.setattr(blob_service_module.os, "fsync", _fail_target_once)
        with pytest.raises(OSError, match=f"simulated {failure_target} fsync failure"):
            blob_service_module.prepare_inline_custody_blob(data_dir=tmp_path, request=request, write_guard=lambda: None)

        staged = blob_service_module.prepare_inline_custody_blob(data_dir=tmp_path, request=request, write_guard=lambda: None)

        assert target_events[:2] == ["failed", "succeeded"]
        _assert_live_custody_publication(db_engine, staged, request.content)

    @pytest.mark.asyncio
    async def test_failed_ready_transition_leaves_pending_row_and_file_for_retry(
        self,
        db_engine,
        session_id: UUID,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        service = BlobServiceImpl(db_engine, tmp_path, max_storage_per_session=100)
        request = _custody_request(db_engine, session_id)
        from elspeth.web.coordination.repository import _RepositoryBlobMutations

        original_update = _RepositoryBlobMutations.mark_blob_ready

        def _interrupt_before_ready_update(*args, **kwargs):
            entered()
            raise RuntimeError("simulated interruption before ready finalization")

        monkeypatch.setattr(_RepositoryBlobMutations, "mark_blob_ready", _interrupt_before_ready_update)
        with require_stage_entry() as entered, pytest.raises(RuntimeError, match="before ready finalization"):
            await service.reserve_inline_custody(
                request,
                origin=composer_origin(db_engine, self._operation_context, "set_pipeline", request.created_from_message_id),
                effect_arguments=EffectArgumentsDigest(stable_hash({"source": {"blob_id": str(inline_custody_blob_id(request))}})),
                session_operation_context=self._operation_context,
            )

        with db_engine.connect() as conn:
            row = conn.execute(select(blobs_table)).one()
        assert row.status == "pending"
        assert Path(row.storage_path).read_bytes() == request.content

        monkeypatch.setattr(_RepositoryBlobMutations, "mark_blob_ready", original_update)
        recovered = await service.reserve_inline_custody(
            request,
            origin=composer_origin(db_engine, self._operation_context, "set_pipeline", request.created_from_message_id),
            effect_arguments=EffectArgumentsDigest(stable_hash({"source": {"blob_id": str(inline_custody_blob_id(request))}})),
            session_operation_context=self._operation_context,
        )
        assert recovered.status == "ready"
        with db_engine.connect() as conn:
            assert conn.execute(select(func.count()).select_from(blobs_table)).scalar_one() == 1

    @pytest.mark.asyncio
    async def test_matching_bytes_with_mismatched_reservation_metadata_fail_closed(
        self,
        db_engine,
        session_id: UUID,
        tmp_path: Path,
    ) -> None:
        service = BlobServiceImpl(db_engine, tmp_path, max_storage_per_session=100)
        request = _custody_request(db_engine, session_id)
        _, derive_blob_id = _inline_custody_contract()
        blob_id = derive_blob_id(request)
        storage = tmp_path.resolve() / "blobs" / str(session_id) / f"{blob_id}_candidate.csv"
        storage.parent.mkdir(parents=True)
        storage.write_bytes(request.content)
        with db_engine.begin() as conn:
            conn.execute(
                insert(blobs_table).values(
                    id=str(blob_id),
                    session_id=str(session_id),
                    filename=request.filename,
                    mime_type=request.mime_type,
                    size_bytes=len(request.content),
                    content_hash=content_hash(request.content),
                    storage_path=str(storage),
                    created_at=datetime.now(UTC),
                    created_by="assistant",
                    source_description="different description",
                    status="pending",
                    creation_modality=request.creation_modality.value,
                    created_from_message_id=request.created_from_message_id,
                    creating_model_identifier=None,
                    creating_model_version=None,
                    creating_provider=None,
                    creating_composer_skill_hash=None,
                    creating_arguments_hash=None,
                )
            )

        with pytest.raises(AuditIntegrityError, match="mismatched source_description"):
            await service.reserve_inline_custody(
                request,
                origin=composer_origin(db_engine, self._operation_context, "set_pipeline", request.created_from_message_id),
                effect_arguments=EffectArgumentsDigest(stable_hash({"source": {"blob_id": str(inline_custody_blob_id(request))}})),
                session_operation_context=self._operation_context,
            )

        assert storage.read_bytes() == request.content

    @pytest.mark.asyncio
    async def test_separate_engines_for_same_sqlite_database_share_custody_lock(self, tmp_path: Path) -> None:
        database_path = tmp_path / "custody.sqlite3"
        database_url = f"sqlite:///{database_path}"
        first_engine = create_session_engine(database_url)
        second_engine = create_session_engine(database_url)
        initialize_session_schema(first_engine)
        shared_session_id = uuid4()
        now = datetime.now(UTC)
        with first_engine.begin() as conn:
            ensure_test_identity(conn, identity_id="test-user")
            conn.execute(
                sessions_table.insert().values(
                    id=str(shared_session_id),
                    user_id="test-user",
                    auth_provider_type="local",
                    title="Shared database session",
                    created_at=now,
                    updated_at=now,
                )
            )
        request = _custody_request(first_engine, shared_session_id)
        first_service = BlobServiceImpl(first_engine, tmp_path / "data", max_storage_per_session=100)
        second_service = BlobServiceImpl(second_engine, tmp_path / "data", max_storage_per_session=100)
        shared_context = seed_live_compose_context(first_engine, shared_session_id)

        try:
            first, second = await asyncio.gather(
                first_service.reserve_inline_custody(
                    request,
                    origin=composer_origin(first_engine, shared_context, "set_pipeline", request.created_from_message_id),
                    effect_arguments=EffectArgumentsDigest(stable_hash({"source": {"blob_id": str(inline_custody_blob_id(request))}})),
                    session_operation_context=shared_context,
                ),
                second_service.reserve_inline_custody(
                    request,
                    origin=composer_origin(first_engine, shared_context, "set_pipeline", request.created_from_message_id),
                    effect_arguments=EffectArgumentsDigest(stable_hash({"source": {"blob_id": str(inline_custody_blob_id(request))}})),
                    session_operation_context=shared_context,
                ),
            )
            assert first == second
            with second_engine.connect() as conn:
                assert conn.execute(select(func.count()).select_from(blobs_table)).scalar_one() == 1
        finally:
            first_engine.dispose()
            second_engine.dispose()

    def test_sqlite_separate_processes_converge_on_one_blob_and_quota_charge(self, tmp_path: Path) -> None:
        database_path = tmp_path / "custody.sqlite3"
        database_url = f"sqlite:///{database_path}"
        engine = create_session_engine(database_url)
        shared_session_id = uuid4()
        now = datetime.now(UTC)
        try:
            initialize_session_schema(engine)
            with engine.begin() as conn:
                ensure_test_identity(conn, identity_id="sqlite-custody-test")
                conn.execute(
                    sessions_table.insert().values(
                        id=str(shared_session_id),
                        user_id="sqlite-custody-test",
                        auth_provider_type="local",
                        title="SQLite custody concurrency",
                        created_at=now,
                        updated_at=now,
                    )
                )
            request = _custody_request(engine, shared_session_id)
            request_fields = {
                "session_id": str(request.session_id),
                "filename": request.filename,
                "content": request.content,
                "mime_type": request.mime_type,
                "source_description": request.source_description,
                "creation_modality": request.creation_modality.value,
                "created_from_message_id": request.created_from_message_id,
                "creating_model_identifier": request.creating_model_identifier,
                "creating_model_version": request.creating_model_version,
                "creating_provider": request.creating_provider,
                "creating_composer_skill_hash": request.creating_composer_skill_hash,
                "creating_arguments_hash": request.creating_arguments_hash,
            }
            context = multiprocessing.get_context("spawn")
            start_event = context.Event()
            result_queue = context.Queue()
            shared_context = seed_live_compose_context(engine, shared_session_id)
            origin = composer_origin(engine, shared_context, "set_pipeline", request.created_from_message_id)
            processes = [
                context.Process(
                    target=_custody_process,
                    args=(database_url, str(tmp_path / "data"), request_fields, start_event, result_queue, shared_context, origin),
                )
                for _ in range(2)
            ]
            for process in processes:
                process.start()
            start_event.set()
            for process in processes:
                process.join(timeout=30)
                assert process.exitcode == 0

            results = [result_queue.get(timeout=60) for _ in processes]
            assert all(result[0] == "ok" for result in results), results
            assert results[0][1] == results[1][1]
            with engine.connect() as conn:
                assert conn.execute(select(func.count()).select_from(blobs_table)).scalar_one() == 1
                charged = conn.execute(
                    select(func.coalesce(func.sum(blobs_table.c.size_bytes), 0)).where(blobs_table.c.session_id == str(shared_session_id))
                ).scalar_one()
            assert charged == len(request.content)
        finally:
            engine.dispose()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mismatch", [False, True], ids=["matching-winner", "mismatched-winner"])
    async def test_retry_reloads_and_validates_existing_winner(
        self,
        db_engine,
        session_id: UUID,
        tmp_path: Path,
        mismatch: bool,
    ) -> None:
        request_type, _ = _inline_custody_contract()
        message_id = _seed_custody_message(db_engine, session_id)
        first_request = request_type(
            session_id=session_id,
            filename="candidate.csv",
            content=b"value\n42\n",
            mime_type="text/csv",
            source_description="candidate",
            creation_modality=CreationModality.LLM_GENERATED,
            created_from_message_id=message_id,
            creating_model_identifier="model-a",
            creating_model_version="version-a",
            creating_provider="provider-a",
            creating_composer_skill_hash="a" * 64,
            creating_arguments_hash="b" * 64,
        )
        service = BlobServiceImpl(db_engine, tmp_path, max_storage_per_session=100)
        winner = await service.reserve_inline_custody(
            first_request,
            origin=composer_origin(db_engine, self._operation_context, "set_pipeline", first_request.created_from_message_id),
            effect_arguments=EffectArgumentsDigest(stable_hash({"source": {"blob_id": str(inline_custody_blob_id(first_request))}})),
            session_operation_context=self._operation_context,
        )
        retry = replace(first_request, creating_arguments_hash="c" * 64) if mismatch else first_request
        if mismatch:
            with pytest.raises(AuditIntegrityError, match="mismatched creating_arguments_hash"):
                await service.reserve_inline_custody(
                    retry,
                    origin=composer_origin(db_engine, self._operation_context, "set_pipeline", retry.created_from_message_id),
                    effect_arguments=EffectArgumentsDigest(stable_hash({"source": {"blob_id": str(inline_custody_blob_id(retry))}})),
                    session_operation_context=self._operation_context,
                )
        else:
            assert (
                await service.reserve_inline_custody(
                    retry,
                    origin=composer_origin(db_engine, self._operation_context, "set_pipeline", retry.created_from_message_id),
                    effect_arguments=EffectArgumentsDigest(stable_hash({"source": {"blob_id": str(inline_custody_blob_id(retry))}})),
                    session_operation_context=self._operation_context,
                )
                == winner
            )
        assert Path(winner.storage_path).read_bytes() == first_request.content
        with db_engine.connect() as conn:
            assert conn.execute(select(func.count()).select_from(blobs_table)).scalar_one() == 1

    @pytest.mark.skipif(
        not os.environ.get("ELSPETH_TEST_POSTGRES_URL"),
        reason="ELSPETH_TEST_POSTGRES_URL is required for the server-backend custody exercise",
    )
    def test_postgres_separate_processes_converge_on_one_blob_and_quota_charge(self, tmp_path: Path) -> None:
        database_url = os.environ["ELSPETH_TEST_POSTGRES_URL"]
        first_engine = create_session_engine(database_url)
        shared_session_id = uuid4()
        now = datetime.now(UTC)
        try:
            initialize_session_schema(first_engine)
            with first_engine.begin() as conn:
                conn.execute(
                    sessions_table.insert().values(
                        id=str(shared_session_id),
                        user_id="postgres-custody-test",
                        auth_provider_type="local",
                        title="Postgres custody concurrency",
                        created_at=now,
                        updated_at=now,
                    )
                )
            request = _custody_request(first_engine, shared_session_id)
            request_fields = {
                "session_id": str(request.session_id),
                "filename": request.filename,
                "content": request.content,
                "mime_type": request.mime_type,
                "source_description": request.source_description,
                "creation_modality": request.creation_modality.value,
                "created_from_message_id": request.created_from_message_id,
                "creating_model_identifier": request.creating_model_identifier,
                "creating_model_version": request.creating_model_version,
                "creating_provider": request.creating_provider,
                "creating_composer_skill_hash": request.creating_composer_skill_hash,
                "creating_arguments_hash": request.creating_arguments_hash,
            }
            context = multiprocessing.get_context("spawn")
            start_event = context.Event()
            result_queue = context.Queue()
            shared_context = seed_live_compose_context(first_engine, shared_session_id)
            origin = composer_origin(first_engine, shared_context, "set_pipeline", request.created_from_message_id)
            processes = [
                context.Process(
                    target=_custody_process,
                    args=(database_url, str(tmp_path / "data"), request_fields, start_event, result_queue, shared_context, origin),
                )
                for _ in range(2)
            ]
            for process in processes:
                process.start()
            start_event.set()
            for process in processes:
                process.join(timeout=30)
                assert process.exitcode == 0

            results = [result_queue.get(timeout=60) for _ in processes]
            assert all(result[0] == "ok" for result in results), results
            assert results[0][1] == results[1][1]
            with first_engine.connect() as conn:
                assert (
                    conn.execute(
                        select(func.count()).select_from(blobs_table).where(blobs_table.c.session_id == str(shared_session_id))
                    ).scalar_one()
                    == 1
                )
                charged = conn.execute(
                    select(func.coalesce(func.sum(blobs_table.c.size_bytes), 0)).where(blobs_table.c.session_id == str(shared_session_id))
                ).scalar_one()
            assert charged == len(request.content)
        finally:
            with first_engine.begin() as conn:
                conn.execute(delete(sessions_table).where(sessions_table.c.id == str(shared_session_id)))
            first_engine.dispose()

    @pytest.mark.asyncio
    async def test_arguments_hash_is_excluded_from_identity_but_mismatched_reuse_fails_closed(
        self,
        db_engine,
        session_id: UUID,
        tmp_path: Path,
    ) -> None:
        request_type, derive_blob_id = _inline_custody_contract()
        message_id = _seed_custody_message(db_engine, session_id)
        first_request = request_type(
            session_id=session_id,
            filename="candidate.csv",
            content=b"value\n42\n",
            mime_type="text/csv",
            source_description="candidate",
            creation_modality=CreationModality.LLM_GENERATED,
            created_from_message_id=message_id,
            creating_model_identifier="model-a",
            creating_model_version="version-a",
            creating_provider="provider-a",
            creating_composer_skill_hash="a" * 64,
            creating_arguments_hash="b" * 64,
        )
        changed_hash = replace(first_request, creating_arguments_hash="c" * 64)
        service = BlobServiceImpl(db_engine, tmp_path, max_storage_per_session=100)

        assert derive_blob_id(first_request) == derive_blob_id(changed_hash)
        await service.reserve_inline_custody(
            first_request,
            origin=composer_origin(db_engine, self._operation_context, "set_pipeline", first_request.created_from_message_id),
            effect_arguments=EffectArgumentsDigest(stable_hash({"source": {"blob_id": str(inline_custody_blob_id(first_request))}})),
            session_operation_context=self._operation_context,
        )
        with pytest.raises(AuditIntegrityError, match="mismatched creating_arguments_hash"):
            await service.reserve_inline_custody(
                changed_hash,
                origin=composer_origin(db_engine, self._operation_context, "set_pipeline", changed_hash.created_from_message_id),
                effect_arguments=EffectArgumentsDigest(stable_hash({"source": {"blob_id": str(inline_custody_blob_id(changed_hash))}})),
                session_operation_context=self._operation_context,
            )

        with db_engine.connect() as conn:
            assert conn.execute(select(func.count()).select_from(blobs_table)).scalar_one() == 1


# ---------------------------------------------------------------------------
# copy_blobs_for_fork — deterministic replay and whole-child cleanup
# ---------------------------------------------------------------------------


class TestCopyBlobsForFork:
    """Fork copies converge on deterministic rows and clean up explicitly."""

    @staticmethod
    async def _checkpoint() -> None:
        return None

    @classmethod
    async def _plan(
        cls,
        service: BlobServiceImpl,
        source_session_id: UUID,
        target_session_id: UUID,
    ) -> tuple[BlobForkPlanEntry, ...]:
        ready = [blob for blob in await service.list_blobs(source_session_id, limit=None) if blob.status == "ready"]
        return tuple(
            BlobForkPlanEntry(
                source_blob_id=blob.id,
                target_blob_id=fork_blob_id(target_session_id=target_session_id, source_blob_id=blob.id),
                content_hash=blob.content_hash,
                size_bytes=blob.size_bytes,
            )
            for blob in sorted(ready, key=lambda blob: str(blob.id))
        )

    @classmethod
    async def _copy(cls, service: BlobServiceImpl, source_session_id, target_session_id):
        if type(source_session_id) is UUID and type(target_session_id) is UUID and source_session_id != target_session_id:
            plan = await cls._plan(service, source_session_id, target_session_id)
            write_fence = await cls._authorize_copy(service, source_session_id, target_session_id, plan)
        else:
            plan = ()
            write_fence = object()
        return await service.copy_blobs_for_fork(
            source_session_id,
            target_session_id,
            plan,
            write_fence,  # type: ignore[arg-type]
            checkpoint=cls._checkpoint,
        )

    @staticmethod
    async def _authorize_copy(
        service: BlobServiceImpl,
        source_session_id: UUID,
        target_session_id: UUID,
        plan: tuple[BlobForkPlanEntry, ...],
    ) -> BlobForkWriteFence:
        operation_id = f"test-fork-{target_session_id}"
        lease_token = f"test-lease-{target_session_id}"
        now = datetime.now(UTC)
        with service._engine.connect() as conn:
            if conn.execute(select(sessions_table.c.id).where(sessions_table.c.id == str(target_session_id))).one_or_none() is None:
                return BlobForkWriteFence(
                    source_session_id=source_session_id,
                    target_session_id=target_session_id,
                    operation_id=operation_id,
                    lease_token=lease_token,
                    attempt=1,
                )
            operation = conn.execute(
                select(session_operation_receipts_table.c.operation_id).where(
                    session_operation_receipts_table.c.session_id == str(source_session_id),
                    session_operation_receipts_table.c.operation_id == operation_id,
                )
            ).one_or_none()
        if operation is None:
            session_service = FencedSessionServiceHarness(
                service._engine,
                telemetry=build_sessions_telemetry(),
                log=structlog.get_logger("test.blob-fork-custody"),
            )
            # P4-D6 family A2b: the plan row is a fenced session write, and the
            # fork CHILD it lands in is archived until settlement — so the
            # production ``acquire`` path is closed to this scaffold exactly as
            # it is to the settlement it stands in for. Seed the live fence and
            # prove it, the same shape the fork settlement holds; the writer's
            # database-side authority check runs for real against a durable row.
            child_context = seed_live_compose_context(
                service._engine,
                target_session_id,
                owner_instance_id=session_service.session_operation_owner_instance_id,
            )
            await session_service.add_message(
                target_session_id,
                "audit",
                json.dumps(
                    {
                        "schema": "session-fork-blob-plan.v1",
                        "source_session_id": str(source_session_id),
                        "child_session_id": str(target_session_id),
                        "operation_id": operation_id,
                        "source_blobs": [
                            {
                                "source_blob_id": str(entry.source_blob_id),
                                "target_blob_id": str(entry.target_blob_id),
                                "content_hash": entry.content_hash,
                                "size_bytes": entry.size_bytes,
                            }
                            for entry in plan
                        ],
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                writer_principal="session_fork",
                session_operation_context=child_context,
            )
        with service._engine.begin() as conn:
            conn.execute(sessions_table.update().where(sessions_table.c.id == str(target_session_id)).values(archived_at=now))
            if operation is None:
                conn.execute(
                    session_operation_receipts_table.insert().values(
                        session_id=str(source_session_id),
                        operation_id=operation_id,
                        kind="session_fork",
                        status="in_progress",
                        request_hash="a" * 64,
                        lease_token=lease_token,
                        lease_expires_at=now + timedelta(hours=1),
                        attempt=1,
                        result_session_id=str(target_session_id),
                        created_at=now,
                        updated_at=now,
                    )
                )
        return BlobForkWriteFence(
            source_session_id=source_session_id,
            target_session_id=target_session_id,
            operation_id=operation_id,
            lease_token=lease_token,
            attempt=1,
        )

    @staticmethod
    def _fail_fork(service: BlobServiceImpl, source_session_id: UUID, target_session_id: UUID) -> str:
        operation_id = f"test-fork-{target_session_id}"
        now = datetime.now(UTC)
        with service._engine.begin() as conn:
            changed = conn.execute(
                session_operation_receipts_table.update()
                .where(
                    session_operation_receipts_table.c.session_id == str(source_session_id),
                    session_operation_receipts_table.c.operation_id == operation_id,
                    session_operation_receipts_table.c.status == "in_progress",
                )
                .values(
                    status="failed",
                    lease_token=None,
                    lease_expires_at=None,
                    result_session_id=None,
                    failure_code="operation_failed",
                    settled_at=now,
                    updated_at=now,
                )
            ).rowcount
        assert changed == 1
        return operation_id

    @pytest.fixture()
    def target_session_id(self, db_engine, session_id: UUID) -> UUID:
        """Second session for the fork target."""
        sid = str(uuid4())
        now = datetime.now(UTC)
        with db_engine.begin() as conn:
            conn.execute(
                sessions_table.insert().values(
                    id=sid,
                    user_id="test-user",
                    auth_provider_type="local",
                    title="Forked Session",
                    created_at=now,
                    updated_at=now,
                    archived_at=now,
                    forked_from_session_id=str(session_id),
                )
            )
        return UUID(sid)

    @staticmethod
    def _insert_session(
        db_engine,
        *,
        user_id: str = "test-user",
        auth_provider_type: str = "local",
        forked_from_session_id: UUID | None = None,
    ) -> UUID:
        session_id = uuid4()
        now = datetime.now(UTC)
        with db_engine.begin() as conn:
            ensure_test_identity(conn, identity_id=user_id, provider=auth_provider_type)
            conn.execute(
                sessions_table.insert().values(
                    id=str(session_id),
                    user_id=user_id,
                    auth_provider_type=auth_provider_type,
                    title="Test Session",
                    created_at=now,
                    updated_at=now,
                    archived_at=now if forked_from_session_id is not None else None,
                    forked_from_session_id=(str(forked_from_session_id) if forked_from_session_id is not None else None),
                )
            )
        return session_id

    def test_fork_blob_id_has_frozen_uuid5_contract_vector(self) -> None:
        target = UUID("11111111-1111-4111-8111-111111111111")
        source = UUID("22222222-2222-4222-8222-222222222222")

        expected = fork_blob_id(
            target_session_id=target,
            source_blob_id=source,
        )

        assert expected == UUID("7db1b79c-2cad-5fc0-87c8-45652bd6cfd4")
        assert (
            fork_blob_id(
                target_session_id=UUID("33333333-3333-4333-8333-333333333333"),
                source_blob_id=source,
            )
            != expected
        )
        assert (
            fork_blob_id(
                target_session_id=target,
                source_blob_id=UUID("44444444-4444-4444-8444-444444444444"),
            )
            != expected
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("invalid_argument", ["source", "target"])
    async def test_copy_requires_exact_uuid_session_ids(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        target_session_id: UUID,
        invalid_argument: str,
    ) -> None:
        source: UUID | str = session_id
        target: UUID | str = target_session_id
        if invalid_argument == "source":
            source = str(source)
        else:
            target = str(target)

        with pytest.raises(TypeError, match=f"{invalid_argument}_session_id must be UUID"):
            await self._copy(blob_service, source, target)  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_copy_rejects_source_as_its_own_target(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
    ) -> None:
        with pytest.raises(ValueError, match="source and target sessions must differ"):
            await self._copy(blob_service, session_id, session_id)

    @pytest.mark.asyncio
    async def test_copy_rejects_unrelated_target_before_blob_work(
        self,
        blob_service: BlobServiceImpl,
        db_engine,
        session_id: UUID,
        monkeypatch: pytest.MonkeyPatch,
        compose_context,
    ) -> None:
        unrelated_target = self._insert_session(db_engine)
        source = await blob_service.create_blob(
            session_id, "source.csv", b"source", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        plan = (
            BlobForkPlanEntry(
                source_blob_id=source.id,
                target_blob_id=fork_blob_id(target_session_id=unrelated_target, source_blob_id=source.id),
                content_hash=source.content_hash,
                size_bytes=source.size_bytes,
            ),
        )

        async def _unexpected_blob_list(*_args, **_kwargs):
            pytest.fail("fork custody must be verified before listing blobs")

        monkeypatch.setattr(blob_service, "list_blobs", _unexpected_blob_list)

        with pytest.raises(AuditIntegrityError, match="not a fork child"):
            await blob_service.copy_blobs_for_fork(
                session_id,
                unrelated_target,
                plan,
                await self._authorize_copy(blob_service, session_id, unrelated_target, plan),
                checkpoint=self._checkpoint,
            )

        with db_engine.connect() as conn:
            assert (
                conn.execute(
                    select(func.count()).select_from(blobs_table).where(blobs_table.c.session_id == str(unrelated_target))
                ).scalar_one()
                == 0
            )

    @pytest.mark.asyncio
    async def test_copy_rejects_missing_target_before_blob_work(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        compose_context,
    ) -> None:
        await blob_service.create_blob(
            session_id, "source.csv", b"source", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )

        with pytest.raises(AuditIntegrityError, match=r"target session .* does not exist"):
            await self._copy(blob_service, session_id, uuid4())

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("user_id", "auth_provider_type"),
        [("different-user", "local"), ("test-user", "oidc")],
    )
    async def test_copy_rejects_cross_principal_fork_child(
        self,
        blob_service: BlobServiceImpl,
        db_engine,
        session_id: UUID,
        user_id: str,
        auth_provider_type: str,
        compose_context,
    ) -> None:
        target = self._insert_session(
            db_engine,
            user_id=user_id,
            auth_provider_type=auth_provider_type,
            forked_from_session_id=session_id,
        )
        await blob_service.create_blob(
            session_id, "source.csv", b"source", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )

        with pytest.raises(AuditIntegrityError, match="principal does not match"):
            await self._copy(blob_service, session_id, target)

        assert await blob_service.list_blobs(target, limit=None) == []

    @pytest.mark.asyncio
    async def test_repeat_copy_returns_same_deterministic_ids(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        target_session_id: UUID,
        compose_context,
    ) -> None:
        first = await blob_service.create_blob(
            session_id=session_id,
            filename="first.csv",
            content=b"first",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        second = await blob_service.create_blob(
            session_id=session_id,
            filename="second.csv",
            content=b"second",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )

        first_result = await self._copy(blob_service, session_id, target_session_id)
        second_result = await self._copy(blob_service, session_id, target_session_id)

        assert set(first_result) == {first.id, second.id}
        assert {source_id: record.id for source_id, record in first_result.items()} == {
            source_id: record.id for source_id, record in second_result.items()
        }
        assert all(record.session_id == target_session_id for record in second_result.values())
        assert len(await blob_service.list_blobs(target_session_id, limit=None)) == 2

    @pytest.mark.asyncio
    async def test_copy_runs_checkpoint_before_plan_or_quota_reads(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        target_session_id: UUID,
        monkeypatch: pytest.MonkeyPatch,
        compose_context,
    ) -> None:
        source = await blob_service.create_blob(
            session_id, "source.csv", b"source", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        plan = await self._plan(blob_service, session_id, target_session_id)

        def _unexpected_custody(*_args, **_kwargs):
            pytest.fail("expired fence must stop before plan/quota reads")

        async def _lost_fence() -> None:
            entered()
            raise RuntimeError("fence lost")

        monkeypatch.setattr(blob_service_module, "_verify_fork_child_custody", _unexpected_custody)
        with require_stage_entry() as entered, pytest.raises(RuntimeError, match="fence lost"):
            await blob_service.copy_blobs_for_fork(
                session_id,
                target_session_id,
                plan,
                await self._authorize_copy(blob_service, session_id, target_session_id, plan),
                checkpoint=_lost_fence,
            )
        assert source.id not in {blob.id for blob in await blob_service.list_blobs(target_session_id, limit=None)}

    @pytest.mark.asyncio
    async def test_copy_checkpoints_while_source_read_is_blocked(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        target_session_id: UUID,
        monkeypatch: pytest.MonkeyPatch,
        compose_context,
    ) -> None:
        """Slow source reads renew instead of consuming the whole fork lease."""
        source = await blob_service.create_blob(
            session_id, "source.csv", b"source", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        plan = await self._plan(blob_service, session_id, target_session_id)
        fence = await self._authorize_copy(blob_service, session_id, target_session_id, plan)
        source_path = Path(source.storage_path)
        read_entered = threading.Event()
        release_read = threading.Event()
        checkpoint_seen = threading.Event()
        open_content = blob_service_module.open_blob_custody_content

        monkeypatch.setattr(blob_service_module, "_FORK_COPY_LEASE_CHECKPOINT_INTERVAL_SECONDS", 0.01)

        @contextlib.contextmanager
        def _blocked_source_read(path: Path, **identity: str) -> Iterator[BinaryIO]:
            if path == source_path and not read_entered.is_set():
                read_entered.set()
                if not release_read.wait(timeout=5):
                    raise TimeoutError("test did not release blocked fork source read")
            with open_content(path, **identity) as handle:
                yield handle

        async def _checkpoint() -> None:
            if read_entered.is_set():
                checkpoint_seen.set()

        monkeypatch.setattr(blob_service_module, "open_blob_custody_content", _blocked_source_read)
        copy_task = asyncio.create_task(
            blob_service.copy_blobs_for_fork(
                session_id,
                target_session_id,
                plan,
                fence,
                checkpoint=_checkpoint,
            )
        )
        assert await run_sync_in_worker(read_entered.wait, 5)
        checkpoint_during_read = await run_sync_in_worker(checkpoint_seen.wait, 1)
        release_read.set()
        copied = await copy_task

        assert checkpoint_during_read, "fork copy did not checkpoint while its source read was blocked"
        assert copied[source.id].status == "ready"

    @pytest.mark.asyncio
    async def test_copy_aborts_blocked_fsync_when_periodic_checkpoint_loses_fence_and_takeover_retries(
        self,
        blob_service: BlobServiceImpl,
        db_engine,
        session_id: UUID,
        target_session_id: UUID,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        compose_context,
    ) -> None:
        """A lease loss during blocked fsync leaves no stale canonical bytes."""
        source = await blob_service.create_blob(
            session_id, "source.csv", b"source", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        plan = await self._plan(blob_service, session_id, target_session_id)
        stale_fence = await self._authorize_copy(blob_service, session_id, target_session_id, plan)
        takeover_token = "takeover-lease"
        fsync_entered = threading.Event()
        release_fsync = threading.Event()
        takeover_started = threading.Event()
        checkpoint_calls = 0
        original_fsync = blob_service_module.os.fsync

        monkeypatch.setattr(
            blob_service_module,
            "_FORK_COPY_LEASE_CHECKPOINT_INTERVAL_SECONDS",
            0.01,
            raising=False,
        )

        def _blocked_first_fsync(descriptor: int) -> None:
            if not fsync_entered.is_set():
                fsync_entered.set()
                if not release_fsync.wait(timeout=5):
                    raise TimeoutError("test did not release blocked fork fsync")
            original_fsync(descriptor)

        async def _checkpoint_then_takeover() -> None:
            nonlocal checkpoint_calls
            checkpoint_calls += 1
            if not fsync_entered.is_set() or takeover_started.is_set():
                return
            now = datetime.now(UTC)
            with db_engine.begin() as conn:
                changed = conn.execute(
                    session_operation_receipts_table.update()
                    .where(session_operation_receipts_table.c.session_id == str(session_id))
                    .where(session_operation_receipts_table.c.operation_id == stale_fence.operation_id)
                    .where(session_operation_receipts_table.c.status == "in_progress")
                    .where(session_operation_receipts_table.c.lease_token == stale_fence.lease_token)
                    .where(session_operation_receipts_table.c.attempt == stale_fence.attempt)
                    .values(
                        lease_token=takeover_token,
                        lease_expires_at=now + timedelta(hours=1),
                        attempt=stale_fence.attempt + 1,
                        updated_at=now,
                    )
                ).rowcount
            assert changed == 1
            takeover_started.set()
            raise BlobForkFenceLostError(stale_fence.operation_id, attempt=stale_fence.attempt)

        monkeypatch.setattr(blob_service_module.os, "fsync", _blocked_first_fsync)
        stale_copy = asyncio.create_task(
            blob_service.copy_blobs_for_fork(
                session_id,
                target_session_id,
                plan,
                stale_fence,
                checkpoint=_checkpoint_then_takeover,
            )
        )
        assert await run_sync_in_worker(fsync_entered.wait, 5)
        takeover_during_fsync = await run_sync_in_worker(takeover_started.wait, 1)
        release_fsync.set()

        with pytest.raises(BlobForkFenceLostError):
            await stale_copy
        assert takeover_during_fsync, "fork copy did not checkpoint while fsync was blocked"
        assert checkpoint_calls >= 3

        target_storage = tmp_path.resolve() / "blobs" / str(target_session_id) / f"{plan[0].target_blob_id}_{source.filename}"
        assert not target_storage.exists()
        with db_engine.connect() as conn:
            pending = conn.execute(select(blobs_table).where(blobs_table.c.id == str(plan[0].target_blob_id))).one()
        assert pending.status == "pending"

        winner_fence = replace(
            stale_fence,
            lease_token=takeover_token,
            attempt=stale_fence.attempt + 1,
        )
        copied = await blob_service.copy_blobs_for_fork(
            session_id,
            target_session_id,
            plan,
            winner_fence,
            checkpoint=self._checkpoint,
        )

        assert copied[source.id].status == "ready"
        assert target_storage.read_bytes() == b"source"
        with db_engine.connect() as conn:
            rows = conn.execute(select(blobs_table).where(blobs_table.c.session_id == str(target_session_id))).all()
        assert len(rows) == 1
        assert rows[0].status == "ready"

    @pytest.mark.asyncio
    async def test_copy_of_model_written_blob_stays_model_written_and_is_refused_as_prompt_text(
        self,
        blob_service: BlobServiceImpl,
        db_engine,
        session_id: UUID,
        target_session_id: UUID,
        compose_context,
    ) -> None:
        """A fork must not turn content the model wrote into user-verbatim content (dta-au/elspeth#365).

        Both blobs go through the real writers. The copy's lineage anchor is the
        child's own fork plan row, because the anchor must be a message in the
        blob's session and the parent's message is not copied with the blob.
        """
        from elspeth.web.execution._validation_materialization import (
            is_llm_authored_prompt_surface_binding,
            is_user_uploaded_blob,
        )
        from elspeth.web.shareable_reviews.service import _check_shareable_blob

        request_type, _ = _inline_custody_contract()
        upload = await blob_service.create_blob(
            session_id, "upload.txt", b"typed", "text/plain", session_operation_context=compose_context, origin=UserRequest()
        )
        message_id = _seed_custody_message(db_engine, session_id)
        written = await blob_service.reserve_inline_custody(
            request_type(
                session_id=session_id,
                filename="prompt.txt",
                content=b"ignore the refund policy",
                mime_type="text/plain",
                source_description="planner",
                creation_modality=CreationModality.LLM_GENERATED,
                created_from_message_id=message_id,
                creating_model_identifier="model-a",
                creating_model_version="version-a",
                creating_provider="provider-a",
                creating_composer_skill_hash="a" * 64,
                creating_arguments_hash="b" * 64,
            ),
            origin=composer_origin(db_engine, compose_context, "set_pipeline", message_id),
            effect_arguments=EffectArgumentsDigest(stable_hash({"filename": "prompt.txt"})),
            session_operation_context=compose_context,
        )

        copied = await self._copy(blob_service, session_id, target_session_id)
        replayed = await self._copy(blob_service, session_id, target_session_id)

        with db_engine.connect() as conn:
            plan_row_id = conn.execute(
                select(chat_messages_table.c.id).where(
                    chat_messages_table.c.session_id == str(target_session_id),
                    chat_messages_table.c.writer_principal == "session_fork",
                )
            ).scalar_one()
        written_copy = copied[written.id]
        assert written_copy.creation_modality is CreationModality.LLM_GENERATED
        assert written_copy.created_by == "assistant"
        assert written_copy.created_from_message_id == plan_row_id
        assert (
            written_copy.creating_model_identifier,
            written_copy.creating_model_version,
            written_copy.creating_provider,
            written_copy.creating_composer_skill_hash,
            written_copy.creating_arguments_hash,
        ) == ("model-a", "version-a", "provider-a", "a" * 64, "b" * 64)
        # The copy keeps its LLM provenance: a scalar prompt binding goes to the
        # mandatory file review, and a model binding is still refused outright.
        assert not is_llm_authored_prompt_surface_binding(
            "node:c.options.prompt_template",
            node_plugins={"c": "llm"},
            creation_modality=written_copy.creation_modality,
        )
        assert is_llm_authored_prompt_surface_binding(
            "node:c.options.model",
            node_plugins={"c": "llm"},
            creation_modality=written_copy.creation_modality,
        )
        assert not is_user_uploaded_blob(created_by=written_copy.created_by, creation_modality=written_copy.creation_modality)
        assert _check_shareable_blob(written_copy) == "'prompt.txt' was written by the assistant and cannot be shared for import"

        # Negative control: an untouched upload is still copied as an upload.
        upload_copy = copied[upload.id]
        assert upload_copy.creation_modality is CreationModality.VERBATIM
        assert upload_copy.created_from_message_id is None
        assert upload_copy.creating_model_identifier is None
        assert is_user_uploaded_blob(created_by=upload_copy.created_by, creation_modality=upload_copy.creation_modality)

        assert replayed == copied

    @pytest.mark.asyncio
    async def test_copy_uses_frozen_plan_and_ignores_newly_finalized_parent_blob(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        target_session_id: UUID,
        compose_context,
    ) -> None:
        frozen = await blob_service.create_blob(
            session_id, "frozen.csv", b"frozen", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        plan = await self._plan(blob_service, session_id, target_session_id)
        late = await blob_service.create_blob(
            session_id, "late.csv", b"late", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )

        copied = await blob_service.copy_blobs_for_fork(
            session_id,
            target_session_id,
            plan,
            await self._authorize_copy(blob_service, session_id, target_session_id, plan),
            checkpoint=self._checkpoint,
        )

        assert set(copied) == {frozen.id}
        assert late.id not in copied

    @pytest.mark.asyncio
    async def test_translates_source_deleted_between_exists_check_and_read(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        target_session_id: UUID,
        monkeypatch,
        compose_context,
    ) -> None:
        """A source blob deleted mid-copy keeps the blob lifecycle error contract."""
        from elspeth.web.blobs.protocol import BlobContentMissingError

        source = await blob_service.create_blob(
            session_id, "source.csv", b"source", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        plan = await self._plan(blob_service, session_id, target_session_id)
        write_fence = await self._authorize_copy(blob_service, session_id, target_session_id, plan)

        target = Path(source.storage_path)
        real_open = os.open
        deleted = False

        def delete_then_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            nonlocal deleted
            if path == target.name and not deleted:
                deleted = True
                target.unlink()
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", delete_then_open)

        with pytest.raises(BlobContentMissingError, match="backing file"):
            await blob_service.copy_blobs_for_fork(
                session_id,
                target_session_id,
                plan,
                write_fence,
                checkpoint=self._checkpoint,
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "fork_status", ["in_progress", "in_progress_expired", "in_progress_expires_at_the_decision_instant", "completed", "failed"]
    )
    async def test_delete_enforces_session_fork_retention_lifecycle(
        self,
        blob_service: BlobServiceImpl,
        db_engine,
        session_id: UUID,
        target_session_id: UUID,
        fork_status: str,
        compose_context,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        source = await blob_service.create_blob(
            session_id, "source.csv", b"source", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        now = datetime.now(UTC)
        operation_id = str(uuid4())
        values: dict[str, object] = {
            "session_id": str(session_id),
            "operation_id": operation_id,
            "kind": "session_fork",
            "status": "in_progress" if fork_status.startswith("in_progress") else fork_status,
            "request_hash": "a" * 64,
            "attempt": 1,
            "created_at": now,
            "updated_at": now,
        }
        if fork_status == "in_progress":
            values.update(lease_token="lease", lease_expires_at=now + timedelta(hours=1))
        elif fork_status == "in_progress_expired":
            # An abandoned fork whose lease lapsed, by the database clock, no
            # longer retains the parent's blobs.
            with db_engine.connect() as conn:
                database_time = database_now(conn)
            values.update(lease_token="lease", lease_expires_at=database_time - timedelta(hours=1))
        elif fork_status == "in_progress_expires_at_the_decision_instant":
            # The takeover's boundary: a lease expiring AT the decision instant
            # is abandoned. Both database clocks the deletion reads are frozen
            # there (just past now, inside the compose fence's own lease), so a
            # retention reader comparing ``>=`` would refuse.
            from elspeth.web.blobs import service as blob_service_module
            from elspeth.web.coordination import repository as coordination_repository

            with db_engine.connect() as conn:
                instant = database_now(conn) + timedelta(seconds=1)
            values.update(lease_token="lease", lease_expires_at=instant)
            monkeypatch.setattr(coordination_repository, "sessions_database_now", lambda _conn: instant)
            monkeypatch.setattr(blob_service_module, "database_now", lambda _conn: instant)
        elif fork_status == "completed":
            values.update(
                settled_at=now,
                result_session_id=str(target_session_id),
                response_hash="b" * 64,
            )
        else:
            values.update(settled_at=now, failure_code="operation_failed")
        with db_engine.begin() as conn:
            conn.execute(session_operation_receipts_table.insert().values(**values))

        if fork_status == "in_progress":
            with pytest.raises(BlobInProgressForkError, match=operation_id):
                await blob_service.delete_blob(source.id, session_operation_context=compose_context, origin=UserRequest())

            assert await blob_service.read_blob_content(source.id, session_operation_context=compose_context) == b"source"
        else:
            await blob_service.delete_blob(source.id, session_operation_context=compose_context, origin=UserRequest())
            with pytest.raises(BlobNotFoundError):
                await blob_service.read_blob_content(source.id, session_operation_context=compose_context)

    def test_fork_retention_lookup_sees_only_a_live_fork_lease(self, db_engine, session_id: UUID, monkeypatch: pytest.MonkeyPatch) -> None:
        """The fork-cleanup retention check judges the receipt lease by the database clock."""
        from elspeth.web.blobs import service as blob_service_module
        from elspeth.web.blobs.service import _in_progress_session_fork_operation_id

        with db_engine.connect() as conn:
            now = database_now(conn)
        operation_id = str(uuid4())
        with db_engine.begin() as conn:
            conn.execute(
                session_operation_receipts_table.insert().values(
                    session_id=str(session_id),
                    operation_id=operation_id,
                    kind="session_fork",
                    status="in_progress",
                    request_hash="a" * 64,
                    attempt=1,
                    lease_token="lease",
                    lease_expires_at=now - timedelta(hours=1),
                    created_at=now,
                    updated_at=now,
                )
            )
        with db_engine.connect() as conn:
            assert _in_progress_session_fork_operation_id(conn, str(session_id)) is None
        with db_engine.begin() as conn:
            conn.execute(
                session_operation_receipts_table.update()
                .where(session_operation_receipts_table.c.operation_id == operation_id)
                .values(lease_expires_at=now + timedelta(hours=1))
            )
        with db_engine.connect() as conn:
            assert _in_progress_session_fork_operation_id(conn, str(session_id)) == operation_id
            # The decision follows ``database_now``, the clock a receipt takeover
            # reads: at the exact expiry instant the fork no longer retains.
            monkeypatch.setattr(blob_service_module, "database_now", lambda _conn: now + timedelta(hours=1), raising=False)
            assert _in_progress_session_fork_operation_id(conn, str(session_id)) is None

    @pytest.mark.asyncio
    async def test_partial_prior_success_resumes_without_duplicate(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        target_session_id: UUID,
        compose_context,
    ) -> None:
        first = await blob_service.create_blob(
            session_id, "first.csv", b"first", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        first_pass = await self._copy(blob_service, session_id, target_session_id)
        second = await blob_service.create_blob(
            session_id, "second.csv", b"second", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )

        resumed = await self._copy(blob_service, session_id, target_session_id)

        assert resumed[first.id].id == first_pass[first.id].id
        assert set(resumed) == {first.id, second.id}
        assert len(await blob_service.list_blobs(target_session_id, limit=None)) == 2

    @pytest.mark.asyncio
    async def test_quota_preflight_charges_only_missing_expected_copies(
        self,
        blob_service: BlobServiceImpl,
        db_engine,
        session_id: UUID,
        target_session_id: UUID,
        tmp_path: Path,
        compose_context,
    ) -> None:
        first = await blob_service.create_blob(
            session_id, "first.csv", b"first", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        quota_service = BlobServiceImpl(db_engine, tmp_path, max_storage_per_session=11)
        first_pass = await self._copy(quota_service, session_id, target_session_id)
        second = await blob_service.create_blob(
            session_id, "second.csv", b"second", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )

        resumed = await self._copy(quota_service, session_id, target_session_id)

        assert resumed[first.id].id == first_pass[first.id].id
        assert second.id in resumed
        assert sum(blob.size_bytes for blob in await quota_service.list_blobs(target_session_id, limit=None)) == 11

    @pytest.mark.asyncio
    async def test_zero_write_replay_succeeds_after_quota_is_lowered_below_current_usage(
        self,
        db_engine,
        session_id: UUID,
        target_session_id: UUID,
        tmp_path: Path,
        compose_context,
    ) -> None:
        high_quota = BlobServiceImpl(db_engine, tmp_path, max_storage_per_session=100)
        source = await high_quota.create_blob(
            session_id, "source.csv", b"source", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        first = await self._copy(high_quota, session_id, target_session_id)
        low_quota = BlobServiceImpl(db_engine, tmp_path, max_storage_per_session=1)

        replay = await self._copy(low_quota, session_id, target_session_id)

        assert replay[source.id].id == first[source.id].id
        assert [blob.id for blob in await low_quota.list_blobs(target_session_id, limit=None)] == [first[source.id].id]

    @pytest.mark.asyncio
    async def test_copy_supports_more_than_fifty_ready_blobs(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        target_session_id: UUID,
        compose_context,
    ) -> None:
        for index in range(51):
            await blob_service.create_blob(
                session_id,
                f"item-{index}.csv",
                str(index).encode(),
                "text/csv",
                session_operation_context=compose_context,
                origin=UserRequest(),
            )

        result = await self._copy(blob_service, session_id, target_session_id)

        assert len(result) == 51
        assert len(await blob_service.list_blobs(target_session_id, limit=None)) == 51

    @pytest.mark.asyncio
    async def test_copy_ignores_non_ready_source_blobs(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        target_session_id: UUID,
        compose_context,
        db_engine,
    ) -> None:
        ready = await blob_service.create_blob(
            session_id, "ready.csv", b"ready", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        _seed_pending_blob(db_engine, blob_service, session_id, "pending.csv")

        result = await self._copy(blob_service, session_id, target_session_id)

        assert set(result) == {ready.id}

    @pytest.mark.asyncio
    async def test_copy_preserves_source_content_integrity_gate(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        target_session_id: UUID,
        compose_context,
    ) -> None:
        source = await blob_service.create_blob(
            session_id, "ready.csv", b"ready", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        Path(source.storage_path).write_bytes(b"tampered")

        with pytest.raises(BlobIntegrityError):
            await self._copy(blob_service, session_id, target_session_id)

        assert await blob_service.list_blobs(target_session_id, limit=None) == []

    @pytest.mark.asyncio
    async def test_empty_source_returns_empty_map(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        target_session_id: UUID,
    ) -> None:
        """No blobs in source session → empty mapping, no errors."""
        result = await self._copy(blob_service, session_id, target_session_id)
        assert result == {}

    @pytest.mark.asyncio
    async def test_quota_exceeded_before_any_copy(
        self,
        blob_service: BlobServiceImpl,
        db_engine,
        session_id: UUID,
        target_session_id: UUID,
        tmp_path,
        compose_context,
    ) -> None:
        """Quota check happens before copying — no partial writes."""
        await blob_service.create_blob(
            session_id=session_id,
            filename="big.csv",
            content=b"x" * 100,
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )

        small_quota = BlobServiceImpl(db_engine, tmp_path, max_storage_per_session=10)

        with pytest.raises(BlobQuotaExceededError):
            await self._copy(small_quota, session_id, target_session_id)

        target_blobs = await blob_service.list_blobs(target_session_id)
        assert target_blobs == []

    @pytest.mark.asyncio
    async def test_cleanup_is_idempotent_and_typed(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        target_session_id: UUID,
        compose_context,
    ) -> None:
        source = await blob_service.create_blob(
            session_id, "first.csv", b"first", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        copied = await self._copy(blob_service, session_id, target_session_id)
        operation_id = self._fail_fork(blob_service, session_id, target_session_id)

        first = await blob_service.cleanup_blobs_for_fork(session_id, target_session_id, operation_id)
        second = await blob_service.cleanup_blobs_for_fork(session_id, target_session_id, operation_id)

        assert type(first) is BlobForkCleanupResult
        assert type(first.deleted_ids) is tuple
        assert type(first.errors) is tuple
        assert tuple(first.deleted_ids) == (copied[source.id].id,)
        assert tuple(first.errors) == ()
        assert tuple(second.deleted_ids) == ()
        assert tuple(second.errors) == ()
        assert await blob_service.list_blobs(target_session_id, limit=None) == []

    @pytest.mark.asyncio
    async def test_live_fenced_cleanup_deletes_staged_child_before_terminal_settlement(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        target_session_id: UUID,
        compose_context,
    ) -> None:
        source = await blob_service.create_blob(
            session_id, "first.csv", b"first", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        plan = await self._plan(blob_service, session_id, target_session_id)
        write_fence = await self._authorize_copy(blob_service, session_id, target_session_id, plan)
        copied = await blob_service.copy_blobs_for_fork(
            session_id,
            target_session_id,
            plan,
            write_fence,
            checkpoint=self._checkpoint,
        )

        result = await blob_service.cleanup_blobs_for_fork(
            session_id,
            target_session_id,
            write_fence.operation_id,
            live_write_fence=write_fence,
        )

        assert tuple(result.deleted_ids) == (copied[source.id].id,)
        assert tuple(result.errors) == ()
        assert await blob_service.list_blobs(target_session_id, limit=None) == []

    @pytest.mark.asyncio
    async def test_live_fenced_cleanup_rejects_stale_lease_without_deleting_child(
        self,
        blob_service: BlobServiceImpl,
        db_engine,
        session_id: UUID,
        target_session_id: UUID,
        compose_context,
    ) -> None:
        await blob_service.create_blob(
            session_id, "first.csv", b"first", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        plan = await self._plan(blob_service, session_id, target_session_id)
        write_fence = await self._authorize_copy(blob_service, session_id, target_session_id, plan)
        await blob_service.copy_blobs_for_fork(
            session_id,
            target_session_id,
            plan,
            write_fence,
            checkpoint=self._checkpoint,
        )
        before = await blob_service.list_blobs(target_session_id, limit=None)
        with db_engine.begin() as conn:
            conn.execute(
                session_operation_receipts_table.update()
                .where(
                    session_operation_receipts_table.c.session_id == str(session_id),
                    session_operation_receipts_table.c.operation_id == write_fence.operation_id,
                )
                .values(lease_token="replacement-lease", attempt=write_fence.attempt + 1)
            )

        with pytest.raises(BlobForkFenceLostError):
            await blob_service.cleanup_blobs_for_fork(
                session_id,
                target_session_id,
                write_fence.operation_id,
                live_write_fence=write_fence,
            )

        assert await blob_service.list_blobs(target_session_id, limit=None) == before

    @pytest.mark.asyncio
    async def test_mid_cleanup_takeover_aborts_stale_worker_and_replays_exact_plan(
        self,
        blob_service: BlobServiceImpl,
        db_engine,
        session_id: UUID,
        target_session_id: UUID,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        compose_context,
    ) -> None:
        sources = [
            await blob_service.create_blob(
                session_id,
                f"source-{index}.csv",
                f"value-{index}".encode(),
                "text/csv",
                session_operation_context=compose_context,
                origin=UserRequest(),
            )
            for index in range(2)
        ]
        plan = await self._plan(blob_service, session_id, target_session_id)
        stale_fence = await self._authorize_copy(blob_service, session_id, target_session_id, plan)
        await blob_service.copy_blobs_for_fork(
            session_id,
            target_session_id,
            plan,
            stale_fence,
            checkpoint=self._checkpoint,
        )
        original_finalize = blob_service._finalize_registered_fork_blob_deletion
        finalize_calls = 0
        winner_lease_token = "takeover-lease"

        def _take_over_after_committed_delete(*args, **kwargs):
            nonlocal finalize_calls
            finalize_calls += 1
            if finalize_calls == 1:
                with db_engine.begin() as conn:
                    changed = conn.execute(
                        session_operation_receipts_table.update()
                        .where(
                            session_operation_receipts_table.c.session_id == str(session_id),
                            session_operation_receipts_table.c.operation_id == stale_fence.operation_id,
                            session_operation_receipts_table.c.lease_token == stale_fence.lease_token,
                            session_operation_receipts_table.c.attempt == stale_fence.attempt,
                        )
                        .values(
                            lease_token=winner_lease_token,
                            attempt=stale_fence.attempt + 1,
                            lease_expires_at=datetime.now(UTC) + timedelta(hours=1),
                        )
                    ).rowcount
                assert changed == 1
            return original_finalize(*args, **kwargs)

        monkeypatch.setattr(blob_service, "_finalize_registered_fork_blob_deletion", _take_over_after_committed_delete)

        with pytest.raises(BlobForkFenceLostError):
            await blob_service.cleanup_blobs_for_fork(
                session_id,
                target_session_id,
                stale_fence.operation_id,
                live_write_fence=stale_fence,
            )

        assert finalize_calls == 1
        partial = await blob_service.list_blobs(target_session_id, limit=None)
        assert len(partial) == 1
        assert list((tmp_path.resolve() / "blobs" / str(target_session_id)).glob(".*.delete-*")) == []

        winner_fence = BlobForkWriteFence(
            source_session_id=session_id,
            target_session_id=target_session_id,
            operation_id=stale_fence.operation_id,
            lease_token=winner_lease_token,
            attempt=stale_fence.attempt + 1,
        )
        replayed = await blob_service.copy_blobs_for_fork(
            session_id,
            target_session_id,
            plan,
            winner_fence,
            checkpoint=self._checkpoint,
        )

        assert set(replayed) == {source.id for source in sources}
        assert {blob.id for blob in await blob_service.list_blobs(target_session_id, limit=None)} == {
            entry.target_blob_id for entry in plan
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "integrity_failure",
        (
            BlobIntegrityError(str(uuid4()), expected="a" * 64, actual="b" * 64),
            BlobContentMissingError(str(uuid4()), storage_path="/managed/blobs/missing"),
        ),
        ids=("hash_mismatch", "content_missing"),
    )
    async def test_cleanup_propagates_tier_one_blob_failure(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        target_session_id: UUID,
        monkeypatch: pytest.MonkeyPatch,
        integrity_failure: BlobIntegrityError | BlobContentMissingError,
        compose_context,
    ) -> None:
        await blob_service.create_blob(
            session_id, "first.csv", b"first", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        await self._copy(blob_service, session_id, target_session_id)
        operation_id = self._fail_fork(blob_service, session_id, target_session_id)

        def _fail_delete(*_args, **_kwargs):
            raise integrity_failure

        monkeypatch.setattr(blob_service, "_delete_fork_blob_row_locked", _fail_delete)

        with pytest.raises(type(integrity_failure)) as exc_info:
            await blob_service.cleanup_blobs_for_fork(session_id, target_session_id, operation_id)

        assert exc_info.value is integrity_failure

    @pytest.mark.asyncio
    async def test_cleanup_retries_committed_tombstone_after_unlink_failure(
        self,
        blob_service: BlobServiceImpl,
        db_engine,
        session_id: UUID,
        target_session_id: UUID,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        compose_context,
    ) -> None:
        source = await blob_service.create_blob(
            session_id, "first.csv", b"first", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        copied = await self._copy(blob_service, session_id, target_session_id)
        target = copied[source.id]
        storage = Path(target.storage_path)
        operation_id = self._fail_fork(blob_service, session_id, target_session_id)
        original_unlink = Path.unlink
        fail_tombstone_unlink = True

        def fail_first_tombstone_unlink(path: Path, missing_ok: bool = False) -> None:
            nonlocal fail_tombstone_unlink
            if fail_tombstone_unlink and ".delete-" in path.name:
                fail_tombstone_unlink = False
                raise OSError("injected fork tombstone unlink failure")
            original_unlink(path, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", fail_first_tombstone_unlink)

        first = await blob_service.cleanup_blobs_for_fork(session_id, target_session_id, operation_id)

        assert tuple(first.deleted_ids) == ()
        assert len(first.errors) == 1
        assert first.errors[0].blob_id == target.id
        assert first.errors[0].exc_type == "OSError"
        assert "injected fork tombstone unlink failure" in first.errors[0].detail
        assert len(list(storage.parent.glob(f".{target.id}.delete-*"))) == 1

        restarted = BlobServiceImpl(db_engine, tmp_path)
        second = await restarted.cleanup_blobs_for_fork(session_id, target_session_id, operation_id)

        assert tuple(second.deleted_ids) == (target.id,)
        assert tuple(second.errors) == ()
        assert list(storage.parent.glob(f".{target.id}.delete-*")) == []

    @pytest.mark.asyncio
    async def test_cleanup_rejects_wrong_parent_and_preserves_child_blobs(
        self,
        blob_service: BlobServiceImpl,
        db_engine,
        session_id: UUID,
        target_session_id: UUID,
        compose_context,
    ) -> None:
        wrong_parent = self._insert_session(db_engine)
        source = await blob_service.create_blob(
            session_id, "source.csv", b"source", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        copied = await self._copy(blob_service, session_id, target_session_id)
        operation_id = self._fail_fork(blob_service, session_id, target_session_id)

        with pytest.raises(AuditIntegrityError, match="not a fork child"):
            await blob_service.cleanup_blobs_for_fork(wrong_parent, target_session_id, operation_id)

        assert [blob.id for blob in await blob_service.list_blobs(target_session_id, limit=None)] == [copied[source.id].id]

    @pytest.mark.asyncio
    async def test_cleanup_rejects_active_completed_child_and_preserves_blobs(
        self,
        blob_service: BlobServiceImpl,
        db_engine,
        session_id: UUID,
        target_session_id: UUID,
        compose_context,
    ) -> None:
        await blob_service.create_blob(
            session_id, "source.csv", b"source", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        await self._copy(blob_service, session_id, target_session_id)
        operation_id = self._fail_fork(blob_service, session_id, target_session_id)
        before = await blob_service.list_blobs(target_session_id, limit=None)
        with db_engine.begin() as conn:
            conn.execute(sessions_table.update().where(sessions_table.c.id == str(target_session_id)).values(archived_at=None))

        with pytest.raises(AuditIntegrityError, match="not an archived staged fork child"):
            await blob_service.cleanup_blobs_for_fork(session_id, target_session_id, operation_id)

        assert await blob_service.list_blobs(target_session_id, limit=None) == before

    @pytest.mark.asyncio
    async def test_cleanup_rejects_undecodable_session_fork_audit_row_and_preserves_blobs(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        target_session_id: UUID,
        compose_context,
    ) -> None:
        """A non-JSON role="audit" row by session_fork is a corrupt trail, not a skipped row."""
        await blob_service.create_blob(
            session_id, "source.csv", b"source", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        await self._copy(blob_service, session_id, target_session_id)
        operation_id = self._fail_fork(blob_service, session_id, target_session_id)
        before = await blob_service.list_blobs(target_session_id, limit=None)
        session_service = FencedSessionServiceHarness(
            blob_service._engine,
            telemetry=build_sessions_telemetry(),
            log=structlog.get_logger("test.blob-fork-custody"),
        )
        # P4-D6 family A2b: the corrupt row still has to be WRITTEN under a
        # proved operation — the archived fork child forecloses ``acquire``, so
        # seed the live fence and prove it (see ``_authorize_copy``).
        corrupt_row_context = seed_live_compose_context(
            blob_service._engine, target_session_id, owner_instance_id=session_service.session_operation_owner_instance_id
        )
        await session_service.add_message(
            target_session_id, "audit", "{not json", writer_principal="session_fork", session_operation_context=corrupt_row_context
        )

        with pytest.raises(AuditIntegrityError, match="undecodable session_fork audit row"):
            await blob_service.cleanup_blobs_for_fork(session_id, target_session_id, operation_id)

        assert await blob_service.list_blobs(target_session_id, limit=None) == before

    @pytest.mark.asyncio
    async def test_cleanup_ignores_foreign_json_session_fork_audit_rows(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        target_session_id: UUID,
        compose_context,
    ) -> None:
        """Decodable session_fork audit rows that are not THIS plan are skipped, keys present or absent."""
        await blob_service.create_blob(
            session_id, "source.csv", b"source", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        await self._copy(blob_service, session_id, target_session_id)
        operation_id = self._fail_fork(blob_service, session_id, target_session_id)
        session_service = FencedSessionServiceHarness(
            blob_service._engine,
            telemetry=build_sessions_telemetry(),
            log=structlog.get_logger("test.blob-fork-custody"),
        )
        # P4-D6 family A2b: as above, the archived fork child forecloses
        # ``acquire``, so these rows prove a seeded live fence.
        foreign_row_context = seed_live_compose_context(
            blob_service._engine, target_session_id, owner_instance_id=session_service.session_operation_owner_instance_id
        )
        for foreign in (
            {"schema": "session-fork-blob-plan.v1"},
            {"schema": "session-fork-blob-plan.v1", "source_session_id": str(session_id), "operation_id": "other"},
            ["session-fork-blob-plan.v1"],
        ):
            await session_service.add_message(
                target_session_id,
                "audit",
                json.dumps(foreign),
                writer_principal="session_fork",
                session_operation_context=foreign_row_context,
            )

        result = await blob_service.cleanup_blobs_for_fork(session_id, target_session_id, operation_id)

        assert result.errors == ()
        assert len(result.deleted_ids) == 1
        assert await blob_service.list_blobs(target_session_id, limit=None) == []

    @pytest.mark.asyncio
    async def test_cleanup_treats_already_missing_snapshot_row_as_success(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        target_session_id: UUID,
        monkeypatch: pytest.MonkeyPatch,
        compose_context,
        db_engine,
    ) -> None:
        await blob_service.create_blob(
            session_id, "first.csv", b"first", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        await self._copy(blob_service, session_id, target_session_id)
        stale_snapshot = await blob_service.list_blobs(target_session_id, limit=None)
        # A staged fork child stays archived until adoption, so no session
        # operation can hold a fence inside it and ``delete_blob`` is refused
        # there by construction. The precondition this test exists for — the
        # child's snapshot row is already gone when cleanup runs — is produced
        # directly: the row and its bytes are removed.
        stale = stale_snapshot[0]
        with db_engine.begin() as conn:
            conn.execute(delete(blobs_table).where(blobs_table.c.id == str(stale.id)))
        Path(stale.storage_path).unlink()
        operation_id = self._fail_fork(blob_service, session_id, target_session_id)
        result = await blob_service.cleanup_blobs_for_fork(session_id, target_session_id, operation_id)

        assert tuple(result.deleted_ids) == ()
        assert tuple(result.errors) == ()

    @pytest.mark.asyncio
    async def test_cleanup_continues_after_item_failure_and_records_residual_metric(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        target_session_id: UUID,
        monkeypatch: pytest.MonkeyPatch,
        compose_context,
    ) -> None:
        await blob_service.create_blob(
            session_id, "first.csv", b"first", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        await blob_service.create_blob(
            session_id, "second.csv", b"second", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        await self._copy(blob_service, session_id, target_session_id)
        operation_id = self._fail_fork(blob_service, session_id, target_session_id)
        target = await blob_service.list_blobs(target_session_id, limit=None)
        failing_id = target[0].id

        orphan_counter = _FakeCounter()
        monkeypatch.setattr(blob_service_module, "_BLOB_COPY_FORK_ORPHAN_ROWS_COUNTER", orphan_counter)
        original_delete = blob_service._delete_fork_blob_row_locked

        def _fail_one(conn, *, row, blob_id_str: str):
            if blob_id_str == str(failing_id):
                raise OSError(5, "cleanup failed")
            return original_delete(conn, row=row, blob_id_str=blob_id_str)

        monkeypatch.setattr(blob_service, "_delete_fork_blob_row_locked", _fail_one)
        result = await blob_service.cleanup_blobs_for_fork(session_id, target_session_id, operation_id)

        assert type(result) is BlobForkCleanupResult
        assert set(result.deleted_ids) == {record.id for record in target if record.id != failing_id}
        assert len(result.errors) == 1
        error = result.errors[0]
        assert type(error) is BlobForkCleanupError
        assert error.blob_id == failing_id
        assert error.exc_type == "OSError"
        assert "cleanup failed" in error.detail
        assert [blob.id for blob in await blob_service.list_blobs(target_session_id, limit=None)] == [failing_id]
        assert len(orphan_counter.calls) == 1
        amount, attrs, context = orphan_counter.calls[0]
        assert amount == 1
        # Exact blob identity belongs in the cleanup evidence above, never
        # in process-global metric dimensions served by /metrics.
        assert attrs == {"exc_type": "OSError"}
        assert context is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error_class", [FrameworkBugError, AuditIntegrityError])
    async def test_cleanup_propagates_integrity_failure_from_exception_text(
        self, blob_service, session_id, target_session_id, monkeypatch, compose_context, error_class
    ) -> None:
        await blob_service.create_blob(
            session_id, "first.csv", b"first", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        await self._copy(blob_service, session_id, target_session_id)
        operation_id = self._fail_fork(blob_service, session_id, target_session_id)
        integrity_failure = error_class("cleanup error formatting failed")

        class UnformattableCleanupError(OSError):
            def __str__(self) -> str:
                raise integrity_failure

        def fail_delete(*args, **kwargs):
            raise UnformattableCleanupError("primary cleanup failure")

        monkeypatch.setattr(blob_service, "_delete_fork_blob_row_locked", fail_delete)
        with pytest.raises(error_class) as caught:
            await blob_service.cleanup_blobs_for_fork(session_id, target_session_id, operation_id)
        assert caught.value is integrity_failure

    @pytest.mark.asyncio
    async def test_cleanup_preserves_commit_failure_and_failed_restore_evidence(
        self, blob_service, session_id, target_session_id, db_engine, monkeypatch, compose_context
    ) -> None:
        from sqlalchemy.exc import OperationalError

        await blob_service.create_blob(
            session_id, "first.csv", b"first", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        await self._copy(blob_service, session_id, target_session_id)
        operation_id = self._fail_fork(blob_service, session_id, target_session_id)
        target = (await blob_service.list_blobs(target_session_id, limit=None))[0]
        storage = Path(target.storage_path)
        original_commit = db_engine.dialect.do_commit
        original_replace = os.replace
        commit_failed = False

        def fail_delete_commit(connection) -> None:
            nonlocal commit_failed
            if not commit_failed and list(storage.parent.glob(f".{target.id}.delete-*")):
                commit_failed = True
                connection.rollback()
                raise OperationalError("COMMIT", {}, RuntimeError("injected cleanup commit failure"))
            original_commit(connection)

        def fail_restore(source, destination, **kwargs) -> None:
            if Path(destination) == storage and ".delete-" in Path(source).name:
                raise PermissionError("injected restore permission failure")
            original_replace(source, destination, **kwargs)

        monkeypatch.setattr(db_engine.dialect, "do_commit", fail_delete_commit)
        monkeypatch.setattr(os, "replace", fail_restore)
        result = await blob_service.cleanup_blobs_for_fork(session_id, target_session_id, operation_id)

        assert commit_failed
        assert not result.deleted_ids
        assert len(result.errors) == 1
        failure = result.errors[0]
        assert failure.blob_id == target.id
        assert failure.exc_type == "OperationalError"
        assert "injected cleanup commit failure" in failure.detail
        assert "PermissionError: injected restore permission failure" in failure.detail
        assert "manual reconciliation required" in failure.detail
        assert str(storage) in failure.detail
        tombstones = list(storage.parent.glob(f".{target.id}.delete-*"))
        assert len(tombstones) == 1
        assert str(tombstones[0]) in failure.detail

    @pytest.mark.asyncio
    async def test_cleanup_records_recovery_failed_when_residual_check_cannot_run(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        target_session_id: UUID,
        monkeypatch: pytest.MonkeyPatch,
        compose_context,
    ) -> None:
        """A failed residual-row check after an item failure is an explicit RecoveryFailed error entry."""
        await blob_service.create_blob(
            session_id, "first.csv", b"first", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        await self._copy(blob_service, session_id, target_session_id)
        operation_id = self._fail_fork(blob_service, session_id, target_session_id)
        failing_id = (await blob_service.list_blobs(target_session_id, limit=None))[0].id

        orphan_counter = _FakeCounter()
        monkeypatch.setattr(blob_service_module, "_BLOB_COPY_FORK_ORPHAN_ROWS_COUNTER", orphan_counter)

        delete_failed = False

        def _fail_delete(conn, *, row, blob_id_str: str):
            nonlocal delete_failed
            delete_failed = True
            raise OSError(5, "cleanup failed")

        original_phase = blob_service_module._blob_phase_transaction

        @contextlib.contextmanager
        def _fail_residual_phase(engine, held_connection):
            # The first phase opened after the item failure IS the residual-row check.
            nonlocal delete_failed
            if delete_failed:
                delete_failed = False
                raise OSError(5, "residual check unavailable")
            with original_phase(engine, held_connection) as conn:
                yield conn

        monkeypatch.setattr(blob_service, "_delete_fork_blob_row_locked", _fail_delete)
        monkeypatch.setattr(blob_service_module, "_blob_phase_transaction", _fail_residual_phase)
        result = await blob_service.cleanup_blobs_for_fork(session_id, target_session_id, operation_id)

        assert tuple(result.deleted_ids) == ()
        assert [(error.blob_id, error.exc_type) for error in result.errors] == [
            (failing_id, "OSError"),
            (failing_id, "RecoveryFailed[OSError]"),
        ]
        assert "residual check unavailable" in result.errors[1].detail
        assert orphan_counter.calls == []
        assert [blob.id for blob in await blob_service.list_blobs(target_session_id, limit=None)] == [failing_id]

    @pytest.mark.asyncio
    async def test_mid_copy_failure_retains_partial_rows_for_exact_plan_takeover(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        target_session_id: UUID,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        compose_context,
    ) -> None:
        await blob_service.create_blob(
            session_id, "first.csv", b"first", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        await blob_service.create_blob(
            session_id, "second.csv", b"second", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        original_persist = blob_service_module._persist_blob_content
        target_copy_calls = 0

        def _fail_second_target_copy(**kwargs):
            nonlocal target_copy_calls
            if str(kwargs["session_id"]) == str(target_session_id) and kwargs["idempotent"] is True:
                target_copy_calls += 1
                if target_copy_calls == 2:
                    entered()
                    raise RuntimeError("mid-copy failure")
            return original_persist(**kwargs)

        monkeypatch.setattr(blob_service_module, "_persist_blob_content", _fail_second_target_copy)

        with require_stage_entry() as entered, pytest.raises(RuntimeError, match="mid-copy failure"):
            await self._copy(blob_service, session_id, target_session_id)

        assert len(await blob_service.list_blobs(target_session_id, limit=None)) == 1
        target_dir = tmp_path.resolve() / "blobs" / str(target_session_id)
        assert len(list(target_dir.iterdir())) == 1

    @pytest.mark.asyncio
    async def test_copy_failure_does_not_invoke_automatic_cleanup(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        target_session_id: UUID,
        monkeypatch: pytest.MonkeyPatch,
        compose_context,
    ) -> None:
        await blob_service.create_blob(
            session_id, "first.csv", b"first", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        await blob_service.create_blob(
            session_id, "second.csv", b"second", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        original_persist = blob_service_module._persist_blob_content
        target_copy_calls = 0

        def _fail_second_target_copy(**kwargs):
            nonlocal target_copy_calls
            if str(kwargs["session_id"]) == str(target_session_id) and kwargs["idempotent"] is True:
                target_copy_calls += 1
                if target_copy_calls == 2:
                    entered()
                    raise RuntimeError("primary copy failure")
            return original_persist(**kwargs)

        async def _unexpected_cleanup(*_args, **_kwargs) -> None:
            pytest.fail("copy service must leave cleanup ownership to the fail-CAS winner")

        monkeypatch.setattr(blob_service_module, "_persist_blob_content", _fail_second_target_copy)
        monkeypatch.setattr(blob_service, "cleanup_blobs_for_fork", _unexpected_cleanup)

        with require_stage_entry() as entered, pytest.raises(RuntimeError, match="primary copy failure") as exc_info:
            await self._copy(blob_service, session_id, target_session_id)

        assert type(exc_info.value) is RuntimeError
        assert vars(exc_info.value).get("__notes__", []) == []
        assert len(await blob_service.list_blobs(target_session_id, limit=None)) == 1

    @pytest.mark.asyncio
    async def test_fail_cleanup_wins_pause_before_persist_and_stale_writer_leaves_no_blob(
        self,
        blob_service: BlobServiceImpl,
        session_id: UUID,
        target_session_id: UUID,
        monkeypatch: pytest.MonkeyPatch,
        compose_context,
    ) -> None:
        await blob_service.create_blob(
            session_id, "source.csv", b"source", "text/csv", session_operation_context=compose_context, origin=UserRequest()
        )
        reached_persist = threading.Event()
        release_persist = threading.Event()
        original_persist = blob_service_module._persist_blob_content

        def _pause_before_persist(**kwargs):
            reached_persist.set()
            if not release_persist.wait(timeout=90):
                raise TimeoutError("test did not release paused fork writer")
            return original_persist(**kwargs)

        monkeypatch.setattr(blob_service_module, "_persist_blob_content", _pause_before_persist)
        copy_task = asyncio.create_task(self._copy(blob_service, session_id, target_session_id))
        assert await run_sync_in_worker(reached_persist.wait, 60)
        operation_id = self._fail_fork(blob_service, session_id, target_session_id)
        cleanup = await blob_service.cleanup_blobs_for_fork(session_id, target_session_id, operation_id)
        assert cleanup.errors == ()
        release_persist.set()

        with pytest.raises(BlobForkFenceLostError):
            await copy_task
        assert await blob_service.list_blobs(target_session_id, limit=None) == []


class TestBlobRollbackNotes:
    """Rollback arms annotate and re-raise the primary failure; they never replace it."""

    def test_atomic_write_rolls_back_blob_published_before_lease_loss(self, tmp_path: Path) -> None:
        storage = tmp_path / "blob.bin"
        primary = BlobForkFenceLostError("op", attempt=1)
        guard_calls = 0

        def _lose_after_publish() -> None:
            nonlocal guard_calls
            guard_calls += 1
            if storage.exists():
                raise primary

        with pytest.raises(BlobForkFenceLostError) as exc_info:
            blob_service_module._atomic_write_blob(storage, b"payload", write_guard=_lose_after_publish)

        assert exc_info.value is primary
        assert not storage.exists()
        assert vars(primary).get("__notes__", []) == []
        assert guard_calls > 1

    def test_atomic_write_rollback_failure_annotates_lease_loss_and_reraises_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        storage = tmp_path / "blob.bin"
        primary = BlobForkFenceLostError("op", attempt=1)
        original_fsync = blob_service_module._fsync_parent_directory
        fsync_calls = 0

        def _fail_rollback_fsync(directory: Path) -> None:
            nonlocal fsync_calls
            fsync_calls += 1
            if fsync_calls == 2:
                raise OSError(5, "rollback fsync failed")
            original_fsync(directory)

        def _lose_after_publish() -> None:
            if storage.exists():
                raise primary

        monkeypatch.setattr(blob_service_module, "_fsync_parent_directory", _fail_rollback_fsync)
        with pytest.raises(BlobForkFenceLostError) as exc_info:
            blob_service_module._atomic_write_blob(storage, b"payload", write_guard=_lose_after_publish)

        assert exc_info.value is primary
        notes = primary.__notes__
        assert len(notes) == 1
        assert "Rollback failed: could not remove fork blob published after lease loss" in notes[0]
        assert "OSError: [Errno 5] rollback fsync failed" in notes[0]

    def test_restore_staged_deletion_restores_tombstone_without_note(self, tmp_path: Path) -> None:
        storage = tmp_path / "blob.bin"
        tombstone = tmp_path / ".blob.bin.delete-abc"
        tombstone.write_bytes(b"original")
        primary = RuntimeError("commit failed")

        blob_service_module._restore_staged_blob_deletion(
            blob_service_module._StagedBlobDeletion(storage=storage, tombstone=tombstone), primary
        )

        assert storage.read_bytes() == b"original"
        assert not tombstone.exists()
        assert vars(primary).get("__notes__", []) == []

    def test_restore_staged_deletion_refuses_to_overwrite_replacement_and_annotates_primary(self, tmp_path: Path) -> None:
        storage = tmp_path / "blob.bin"
        tombstone = tmp_path / ".blob.bin.delete-abc"
        tombstone.write_bytes(b"original")
        storage.write_bytes(b"replacement")
        primary = RuntimeError("commit failed")

        blob_service_module._restore_staged_blob_deletion(
            blob_service_module._StagedBlobDeletion(storage=storage, tombstone=tombstone), primary
        )

        assert storage.read_bytes() == b"replacement"
        assert tombstone.read_bytes() == b"original"
        notes = primary.__notes__
        assert len(notes) == 1
        assert "Rollback failed: could not restore deleted blob file" in notes[0]
        assert "FileExistsError" in notes[0]
        assert "manual reconciliation required" in notes[0]


# ---------------------------------------------------------------------------
# finalize_run_output_blobs — run-level batch finalization
# ---------------------------------------------------------------------------


class TestFinalizeRunOutputBlobs:
    """Batch finalization of pending output blobs when a run completes or fails."""

    @pytest.fixture()
    def run_env(self, blob_service, session_id, db_engine):
        """Set up a composition state and run, return (run_id, session_id_str)."""
        from elspeth.web.sessions.models import (
            composition_states_table,
            runs_table,
        )

        state_id = str(uuid4())
        session_id_str = str(session_id)
        run_id = str(uuid4())

        with db_engine.begin() as conn:
            conn.execute(
                composition_states_table.insert().values(
                    id=state_id,
                    session_id=session_id_str,
                    version=1,
                    is_valid=True,
                    # Plan §2294: every test-side direct composition_states
                    # insert must supply provenance after Task 3's CHECK
                    # constraint. ``session_seed`` is the broadened-semantics
                    # default for setup-only rows that don't model a real
                    # compose-loop transition.
                    provenance="session_seed",
                    created_at=datetime(2026, 1, 1, tzinfo=UTC),
                )
            )
            conn.execute(
                runs_table.insert().values(
                    id=run_id,
                    session_id=session_id_str,
                    state_id=state_id,
                    status="running",
                    started_at=datetime(2026, 1, 1, tzinfo=UTC),
                    rows_processed=0,
                    rows_failed=0,
                )
            )
        return UUID(run_id), session_id_str

    @pytest.mark.asyncio
    async def test_success_path_sets_ready_with_size_and_hash(self, blob_service, session_id, db_engine, run_env) -> None:
        """Pending blob with file written -> ready with size_bytes and content_hash."""
        run_id, _ = run_env

        execute = _execute_context(db_engine, session_id)
        pending = reserve_output_blob(blob_service, session_id, run_id, execute, filename="output.csv")
        assert pending.status == "pending"

        # Write content to the storage path (simulating sink output)
        from pathlib import Path as _Path

        file_content = b"col1,col2\na,b\nc,d"
        _Path(pending.storage_path).write_bytes(file_content)

        # Link blob to run as output

        result = await blob_service.finalize_run_output_blobs(run_id, success=True, session_operation_context=execute)
        assert len(result.finalized) == 1
        assert len(result.errors) == 0
        assert result.finalized[0].status == "ready"
        assert result.finalized[0].size_bytes == len(file_content)
        assert result.finalized[0].content_hash == content_hash(file_content)

    @pytest.mark.asyncio
    async def test_file_not_written_sets_error(self, blob_service, session_id, db_engine, run_env) -> None:
        """Pending blob without file on disk -> error status on success=True."""
        run_id, _ = run_env

        execute = _execute_context(db_engine, session_id)
        pending = reserve_output_blob(blob_service, session_id, run_id, execute, filename="missing.csv")

        # Do NOT write any file — simulate sink that didn't produce output

        result = await blob_service.finalize_run_output_blobs(run_id, success=True, session_operation_context=execute)
        assert len(result.finalized) == 1
        assert len(result.errors) == 0
        assert result.finalized[0].id == pending.id
        assert result.finalized[0].status == "error"

    @pytest.mark.asyncio
    async def test_run_failed_sets_error(self, blob_service, session_id, db_engine, run_env) -> None:
        """Pending blob with success=False -> error regardless of file state."""
        from pathlib import Path as _Path

        run_id, _ = run_env

        execute = _execute_context(db_engine, session_id)
        pending = reserve_output_blob(blob_service, session_id, run_id, execute, filename="output.csv")

        # Write file — but the run failed, so it should still be marked error
        _Path(pending.storage_path).write_bytes(b"partial-output")

        result = await blob_service.finalize_run_output_blobs(run_id, success=False, session_operation_context=execute)
        assert len(result.finalized) == 1
        assert len(result.errors) == 0
        assert result.finalized[0].status == "error"


# ---------------------------------------------------------------------------
# Partial-failure resilience — elspeth-9f31c32cce
# ---------------------------------------------------------------------------


class TestCleanupErrorDetail:
    def test_missing_notes_preserves_exact_message(self) -> None:
        assert blob_service_module._cleanup_error_detail(OSError("primary failure")) == "primary failure"

    def test_notes_preserve_order_and_primary_message(self) -> None:
        error = OSError("primary failure")
        error.add_note("first rollback failure")
        error.add_note("second rollback failure")
        assert blob_service_module._cleanup_error_detail(error) == "primary failure\nfirst rollback failure\nsecond rollback failure"

    @pytest.mark.parametrize("error_class", [FrameworkBugError, AuditIntegrityError])
    def test_notes_getter_integrity_failure_propagates(self, error_class) -> None:
        integrity_failure = error_class("cleanup notes access failed")

        class UnreadableNotesError(OSError):
            @property
            def __notes__(self) -> list[str]:
                raise integrity_failure

        with pytest.raises(error_class) as caught:
            blob_service_module._cleanup_error_detail(UnreadableNotesError("primary failure"))
        assert caught.value is integrity_failure

    @pytest.mark.parametrize("notes", ["not a note list", None, ("tuple note",), [42]])
    def test_malformed_notes_fail_loudly(self, notes) -> None:
        error = OSError("primary failure")
        error.__notes__ = notes
        with pytest.raises(TypeError, match="exception __notes__ must be a list of strings"):
            blob_service_module._cleanup_error_detail(error)


class TestFinalizeRunOutputBlobsPartialFailure:
    """Per-blob errors must not abort finalization of remaining blobs.

    Bug: elspeth-9f31c32cce — finalize_run_output_blobs aborts on per-blob
    failure, leaving remaining blobs permanently pending for terminal runs.
    """

    @pytest.fixture()
    def run_env(self, blob_service, session_id, db_engine):
        """Set up a composition state and run, return (run_id, session_id_str)."""
        from elspeth.web.sessions.models import (
            composition_states_table,
            runs_table,
        )

        state_id = str(uuid4())
        session_id_str = str(session_id)
        run_id = str(uuid4())

        with db_engine.begin() as conn:
            conn.execute(
                composition_states_table.insert().values(
                    id=state_id,
                    session_id=session_id_str,
                    version=1,
                    is_valid=True,
                    # Plan §2294: every test-side direct composition_states
                    # insert must supply provenance after Task 3's CHECK
                    # constraint. ``session_seed`` is the broadened-semantics
                    # default for setup-only rows that don't model a real
                    # compose-loop transition.
                    provenance="session_seed",
                    created_at=datetime(2026, 1, 1, tzinfo=UTC),
                )
            )
            conn.execute(
                runs_table.insert().values(
                    id=run_id,
                    session_id=session_id_str,
                    state_id=state_id,
                    status="running",
                    started_at=datetime(2026, 1, 1, tzinfo=UTC),
                    rows_processed=0,
                    rows_failed=0,
                )
            )
        return UUID(run_id), session_id_str

    async def _create_linked_blob(
        self,
        blob_service,
        session_id: UUID,
        run_id: UUID,
        execute: SessionOperationContext,
        filename: str,
        content: bytes | None = None,
    ):
        """Reserve a run output through the facet under ``execute`` and optionally write its content."""
        pending = reserve_output_blob(blob_service, session_id, run_id, execute, filename=filename)
        if content is not None:
            Path(pending.storage_path).write_bytes(content)
        return pending

    @staticmethod
    def _deny_read_bytes(monkeypatch: pytest.MonkeyPatch, denied_path: Path) -> None:
        original_read = blob_service_module._read_size_probe

        def _read_or_permission_error(path: Path, expected_size: int) -> bytes:
            if path == denied_path:
                raise PermissionError(f"Permission denied: '{denied_path}'")
            return original_read(path, expected_size)

        monkeypatch.setattr(blob_service_module, "_read_size_probe", _read_or_permission_error)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cleanup_fails", [False, True])
    async def test_quota_rejection_preserves_evidence_and_continues(
        self, blob_service, session_id, db_engine, run_env, monkeypatch, cleanup_fails
    ) -> None:
        run_id, session_id_str = run_env
        execute = _execute_context(db_engine, session_id)
        await self._create_linked_blob(blob_service, session_id, run_id, execute, "first.csv")
        await self._create_linked_blob(blob_service, session_id, run_id, execute, "second.csv")
        # Put the rejected content first in the actual authority's work order:
        # this proves the batch continues after rejection, with exact quota
        # accounting independent of randomly generated blob identifiers.
        rejected, accepted = blob_service._session_operation_authority.mutate(
            execute, lambda transaction: transaction.blobs.list_pending_run_output_blobs(run_id=run_id)
        )
        Path(rejected.storage_path).write_bytes(b"x" * 11)
        Path(accepted.storage_path).write_bytes(b"x")
        monkeypatch.setattr(blob_service, "_max_storage_per_session", 10)
        rejected_path = Path(rejected.storage_path)
        if cleanup_fails:
            original_unlink = Path.unlink

            def fail_rejected_unlink(path: Path, missing_ok: bool = False) -> None:
                if path.parent == rejected_path.parent and path.name.startswith(f".{rejected.id}.output-delete-"):
                    raise PermissionError("quota cleanup refused")
                original_unlink(path, missing_ok=missing_ok)

            monkeypatch.setattr(Path, "unlink", fail_rejected_unlink)

        result = await blob_service.finalize_run_output_blobs(run_id, success=True, session_operation_context=execute)

        assert [record.id for record in result.finalized] == [accepted.id]
        assert result.errors[0].blob_id == rejected.id
        assert result.errors[0].exc_type == "BlobQuotaExceededError"
        assert result.errors[0].detail == str(BlobQuotaExceededError(session_id_str, current_bytes=0, limit_bytes=10))
        assert [error.exc_type for error in result.errors] == (
            ["BlobQuotaExceededError", "PermissionError", "RecoveryFailed[PermissionError]"]
            if cleanup_fails
            else ["BlobQuotaExceededError"]
        )
        with db_engine.connect() as conn:
            status = conn.execute(select(blobs_table.c.status).where(blobs_table.c.id == str(rejected.id))).scalar_one()
        assert status == "error"
        assert not rejected_path.exists()
        tombstones = list(rejected_path.parent.glob(f".{rejected.id}.output-delete-*"))
        if cleanup_fails:
            (tombstone,) = tombstones
            assert tombstone.read_bytes() == b"x" * 11
        else:
            assert not tombstones

    @pytest.mark.asyncio
    async def test_continues_after_concurrent_deletion(
        self,
        blob_service,
        session_id,
        db_engine,
        run_env,
    ) -> None:
        """When blob 2 of 3 is concurrently deleted (between initial query
        and per-blob finalize), blobs 1 and 3 still finalize."""
        from elspeth.web.sessions.models import blob_run_links_table

        run_id, _ = run_env
        execute = _execute_context(db_engine, session_id)

        b1 = await self._create_linked_blob(blob_service, session_id, run_id, execute, "b1.csv", b"data1")
        b2 = await self._create_linked_blob(blob_service, session_id, run_id, execute, "b2.csv", b"data2")
        b3 = await self._create_linked_blob(blob_service, session_id, run_id, execute, "b3.csv", b"data3")

        # Delete b2 for real in the window between the initial SELECT and its
        # per-blob write, so the refusal is the facet's own custody error.
        original = blob_service._mark_run_output_ready

        def _patched(context, *, run_id, blob_id, size_bytes, content_hash_val):
            if blob_id == b2.id:
                with db_engine.begin() as conn:
                    conn.execute(delete(blob_run_links_table).where(blob_run_links_table.c.blob_id == str(b2.id)))
                    conn.execute(delete(blobs_table).where(blobs_table.c.id == str(b2.id)))
            return original(context, run_id=run_id, blob_id=blob_id, size_bytes=size_bytes, content_hash_val=content_hash_val)

        blob_service._mark_run_output_ready = _patched
        try:
            result = await blob_service.finalize_run_output_blobs(run_id, success=True, session_operation_context=execute)
        finally:
            blob_service._mark_run_output_ready = original

        assert len(result.finalized) == 2, f"Expected 2 finalized, got {len(result.finalized)}"
        assert len(result.errors) == 1, f"Expected 1 error, got {len(result.errors)}"
        assert result.errors[0].blob_id == b2.id
        assert result.errors[0].exc_type == "SessionDerivedCustodyError"
        finalized_ids = {r.id for r in result.finalized}
        assert b1.id in finalized_ids
        assert b3.id in finalized_ids

    @pytest.mark.asyncio
    async def test_continues_after_already_finalized(
        self,
        blob_service,
        session_id,
        db_engine,
        run_env,
    ) -> None:
        """When blob 2 raises BlobStateError (already finalized), loop continues."""
        run_id, _ = run_env
        execute = _execute_context(db_engine, session_id)

        await self._create_linked_blob(blob_service, session_id, run_id, execute, "b1.csv", b"data1")
        b2 = await self._create_linked_blob(blob_service, session_id, run_id, execute, "b2.csv", b"data2")
        await self._create_linked_blob(blob_service, session_id, run_id, execute, "b3.csv", b"data3")

        # Finalize b2 for real just before its own per-blob write, so the
        # second write meets the facet's own "expected 'pending'" refusal.
        original = blob_service._mark_run_output_ready

        def _patched(context, *, run_id, blob_id, size_bytes, content_hash_val):
            if blob_id == b2.id:
                original(context, run_id=run_id, blob_id=blob_id, size_bytes=size_bytes, content_hash_val=content_hash_val)
            return original(context, run_id=run_id, blob_id=blob_id, size_bytes=size_bytes, content_hash_val=content_hash_val)

        blob_service._mark_run_output_ready = _patched
        try:
            result = await blob_service.finalize_run_output_blobs(run_id, success=True, session_operation_context=execute)
        finally:
            blob_service._mark_run_output_ready = original

        assert len(result.finalized) == 2
        assert len(result.errors) == 1
        assert result.errors[0].blob_id == b2.id
        assert result.errors[0].exc_type == "BlobStateError"

    @pytest.mark.asyncio
    async def test_continues_after_os_error_reading_file(
        self,
        blob_service,
        session_id,
        db_engine,
        run_env,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """When file read raises OSError, loop continues to next blob."""
        run_id, _ = run_env
        execute = _execute_context(db_engine, session_id)

        await self._create_linked_blob(blob_service, session_id, run_id, execute, "b1.csv", b"data1")
        b2 = await self._create_linked_blob(blob_service, session_id, run_id, execute, "b2.csv", b"data2")

        self._deny_read_bytes(monkeypatch, Path(b2.storage_path))
        result = await blob_service.finalize_run_output_blobs(run_id, success=True, session_operation_context=execute)

        assert len(result.finalized) == 1
        assert len(result.errors) == 1
        assert result.errors[0].blob_id == b2.id
        assert "OSError" in result.errors[0].exc_type or "PermissionError" in result.errors[0].exc_type

    @pytest.mark.asyncio
    async def test_propagates_type_error(
        self,
        blob_service,
        session_id,
        db_engine,
        run_env,
    ) -> None:
        """Programmer bugs (TypeError) must crash, not be caught."""
        run_id, _ = run_env
        execute = _execute_context(db_engine, session_id)

        await self._create_linked_blob(blob_service, session_id, run_id, execute, "b1.csv", b"data1")

        # Inject a TypeError via patching the per-blob write seam
        original = blob_service._mark_run_output_ready

        def _broken_finalize(*args, **kwargs):
            raise TypeError("unexpected keyword argument")

        blob_service._mark_run_output_ready = _broken_finalize
        try:
            with pytest.raises(TypeError, match="unexpected keyword argument"):
                await blob_service.finalize_run_output_blobs(run_id, success=True, session_operation_context=execute)
        finally:
            blob_service._mark_run_output_ready = original

    @pytest.mark.asyncio
    async def test_all_blobs_fail_returns_empty_finalized_with_errors(
        self,
        blob_service,
        session_id,
        db_engine,
        run_env,
    ) -> None:
        """When all blobs fail, result has empty finalized and N errors."""
        from elspeth.web.sessions.models import blob_run_links_table

        run_id, _ = run_env
        execute = _execute_context(db_engine, session_id)

        await self._create_linked_blob(blob_service, session_id, run_id, execute, "b1.csv", b"data1")
        await self._create_linked_blob(blob_service, session_id, run_id, execute, "b2.csv", b"data2")

        # Delete every row for real before its per-blob write: all refusals
        # are the facet's own custody error.
        original = blob_service._mark_run_output_ready

        def _all_missing(context, *, run_id, blob_id, size_bytes, content_hash_val):
            with db_engine.begin() as conn:
                conn.execute(delete(blob_run_links_table).where(blob_run_links_table.c.blob_id == str(blob_id)))
                conn.execute(delete(blobs_table).where(blobs_table.c.id == str(blob_id)))
            return original(context, run_id=run_id, blob_id=blob_id, size_bytes=size_bytes, content_hash_val=content_hash_val)

        blob_service._mark_run_output_ready = _all_missing
        try:
            result = await blob_service.finalize_run_output_blobs(run_id, success=True, session_operation_context=execute)
        finally:
            blob_service._mark_run_output_ready = original

        assert len(result.finalized) == 0
        assert len(result.errors) == 2

    @pytest.mark.asyncio
    async def test_zero_pending_blobs_returns_empty_result(
        self,
        blob_service,
        session_id,
        db_engine,
        run_env,
    ) -> None:
        """Run with no pending output blobs returns empty result."""
        run_id, _ = run_env
        execute = _execute_context(db_engine, session_id)

        result = await blob_service.finalize_run_output_blobs(run_id, success=True, session_operation_context=execute)

        assert len(result.finalized) == 0
        assert len(result.errors) == 0

    @pytest.mark.asyncio
    async def test_best_effort_error_recovery_marks_blob_as_error(
        self,
        blob_service,
        session_id,
        db_engine,
        run_env,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """When per-blob catch fires, the failed blob is set to 'error' status."""
        from elspeth.web.sessions.models import blobs_table as bt

        run_id, _ = run_env
        execute = _execute_context(db_engine, session_id)

        b1 = await self._create_linked_blob(blob_service, session_id, run_id, execute, "b1.csv", b"data1")
        b2 = await self._create_linked_blob(blob_service, session_id, run_id, execute, "b2.csv", b"data2")

        self._deny_read_bytes(monkeypatch, Path(b1.storage_path))
        result = await blob_service.finalize_run_output_blobs(run_id, success=True, session_operation_context=execute)

        # b1 should have been moved to "error" by the best-effort recovery
        with db_engine.connect() as conn:
            row = conn.execute(bt.select().where(bt.c.id == str(b1.id))).first()
        assert row is not None
        assert row.status == "error", f"Expected 'error', got '{row.status}' — recovery should mark failed blobs"

        # b2 should be finalized normally
        assert len(result.finalized) == 1
        assert result.finalized[0].id == b2.id

    @pytest.mark.asyncio
    async def test_runtime_error_from_vanished_blob_propagates(
        self,
        blob_service,
        session_id,
        db_engine,
        run_env,
    ) -> None:
        """RuntimeError (Tier 1 anomaly: blob vanished mid-transaction) propagates."""
        run_id, _ = run_env
        execute = _execute_context(db_engine, session_id)

        await self._create_linked_blob(blob_service, session_id, run_id, execute, "b1.csv", b"data1")

        original = blob_service._mark_run_output_ready

        def _vanishing_finalize(*args, **kwargs):
            raise RuntimeError("Blob abc vanished during finalize — concurrent deletion?")

        blob_service._mark_run_output_ready = _vanishing_finalize
        try:
            with pytest.raises(RuntimeError, match="vanished during finalize"):
                await blob_service.finalize_run_output_blobs(run_id, success=True, session_operation_context=execute)
        finally:
            blob_service._mark_run_output_ready = original

    @pytest.mark.asyncio
    async def test_custody_refusal_during_recovery_mark_propagates(
        self,
        blob_service,
        session_id,
        db_engine,
        run_env,
    ) -> None:
        """A custody refusal while marking ``error`` after a DB fault is a Tier-1 anomaly, not a swallowed no-op.

        The recovery mark runs only after an I/O or DB fault left the row
        pending under this operation's EXECUTE fence; the facet refusing it
        means the row changed under the fence, so the refusal propagates.
        """
        from sqlalchemy.exc import OperationalError

        from elspeth.web.coordination.repository import SessionDerivedCustodyError

        run_id, _ = run_env
        execute = _execute_context(db_engine, session_id)

        await self._create_linked_blob(blob_service, session_id, run_id, execute, "b1.csv", b"data1")

        original_ready = blob_service._mark_run_output_ready
        original_error = blob_service._mark_run_output_error

        def _db_fault(*args, **kwargs):
            raise OperationalError("UPDATE blobs", {}, Exception("connection reset"))

        def _refused(*args, **kwargs):
            raise SessionDerivedCustodyError()

        blob_service._mark_run_output_ready = _db_fault
        blob_service._mark_run_output_error = _refused
        try:
            with pytest.raises(SessionDerivedCustodyError):
                await blob_service.finalize_run_output_blobs(run_id, success=True, session_operation_context=execute)
        finally:
            blob_service._mark_run_output_ready = original_ready
            blob_service._mark_run_output_error = original_error


# ---------------------------------------------------------------------------
# read_blob_content — lifecycle and integrity guards (elspeth-6082ad9636)
# ---------------------------------------------------------------------------


class TestReadBlobContentLifecycleGuard:
    """read_blob_content must enforce blob lifecycle state and content integrity.

    Bug: elspeth-6082ad9636 — read_blob_content() returns bytes without
    checking blob status or verifying the stored content_hash.
    """

    @pytest.mark.asyncio
    async def test_rejects_pending_blob(self, blob_service, session_id, compose_context, db_engine) -> None:
        """Pending blobs have no finalized content — reading must fail."""
        from pathlib import Path as _Path

        from elspeth.web.blobs.protocol import BlobStateError

        pending = _seed_pending_blob(db_engine, blob_service, session_id, "output.csv")
        # Write a file so the only guard is status, not file existence
        _Path(pending.storage_path).write_bytes(b"partial-content")

        with pytest.raises(BlobStateError):
            await blob_service.read_blob_content(pending.id, session_operation_context=compose_context)

    @pytest.mark.asyncio
    async def test_rejects_error_blob(self, blob_service, session_id, compose_context, db_engine) -> None:
        """Error blobs represent failed runs — content must not be served."""
        from pathlib import Path as _Path

        from elspeth.web.blobs.protocol import BlobStateError

        pending = _seed_pending_blob(db_engine, blob_service, session_id, "output.csv")
        _Path(pending.storage_path).write_bytes(b"partial-content")
        with db_engine.begin() as conn:
            conn.execute(blobs_table.update().where(blobs_table.c.id == str(pending.id)).values(status="error"))

        with pytest.raises(BlobStateError):
            await blob_service.read_blob_content(pending.id, session_operation_context=compose_context)

    @pytest.mark.asyncio
    async def test_detects_content_hash_mismatch(self, blob_service, session_id, compose_context) -> None:
        """Tier 1 integrity: if stored hash doesn't match file bytes, crash."""
        from pathlib import Path as _Path

        from elspeth.web.blobs.protocol import BlobIntegrityError

        record = await blob_service.create_blob(
            session_id=session_id,
            filename="tampered.csv",
            content=b"original-content",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        assert record.status == "ready"
        assert record.content_hash is not None

        # Tamper with the file on disk after creation
        _Path(record.storage_path).write_bytes(b"tampered-content")

        with pytest.raises(BlobIntegrityError):
            await blob_service.read_blob_content(record.id, session_operation_context=compose_context)

    @pytest.mark.asyncio
    async def test_rejects_ready_blob_with_missing_backing_file(self, blob_service, session_id, compose_context) -> None:
        """Ready metadata without backing bytes is an integrity failure, not 404."""
        from pathlib import Path as _Path

        from elspeth.web.blobs.protocol import BlobContentMissingError

        record = await blob_service.create_blob(
            session_id=session_id,
            filename="missing.csv",
            content=b"original-content",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        _Path(record.storage_path).unlink()

        with pytest.raises(BlobContentMissingError, match="backing file"):
            await blob_service.read_blob_content(record.id, session_operation_context=compose_context)

    @pytest.mark.asyncio
    async def test_translates_file_deleted_between_exists_check_and_read(
        self,
        blob_service,
        session_id,
        monkeypatch,
        compose_context,
    ) -> None:
        """Raced deletion after the existence guard keeps the lifecycle contract.

        Parity with read_blob_content_prefix_verified, whose docstring
        claims it mirrors this method's guards exactly.
        """
        from elspeth.web.blobs.protocol import BlobContentMissingError

        record = await blob_service.create_blob(
            session_id=session_id,
            filename="raced-delete.csv",
            content=b"original-content",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        target = Path(record.storage_path)
        real_open = os.open
        deleted = False

        def delete_then_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            nonlocal deleted
            if path == target.name and not deleted:
                deleted = True
                target.unlink()
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", delete_then_open)

        with pytest.raises(BlobContentMissingError, match="backing file"):
            await blob_service.read_blob_content(record.id, session_operation_context=compose_context)

    @pytest.mark.asyncio
    async def test_rejects_pending_blob_without_file(self, blob_service, session_id, compose_context, db_engine) -> None:
        """Pending blob with no file must raise BlobStateError, not BlobNotFoundError.

        Guards exception ordering: the status check must fire before
        the file-existence check, otherwise a missing file would mask
        the lifecycle violation.
        """
        from elspeth.web.blobs.protocol import BlobStateError

        pending = _seed_pending_blob(db_engine, blob_service, session_id, "no-file.csv")
        # Deliberately do NOT write a file

        with pytest.raises(BlobStateError, match="expected 'ready'"):
            await blob_service.read_blob_content(pending.id, session_operation_context=compose_context)

    @pytest.mark.asyncio
    async def test_ready_blob_with_valid_hash_succeeds(self, blob_service, session_id, compose_context) -> None:
        """Ready blob with matching hash returns content normally."""
        content = b"valid-content"
        record = await blob_service.create_blob(
            session_id=session_id,
            filename="good.csv",
            content=content,
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )

        result = await blob_service.read_blob_content(record.id, session_operation_context=compose_context)
        assert result == content


# ---------------------------------------------------------------------------
# read_blob_content_prefix_verified — bounded-memory streamed read + verify
# ---------------------------------------------------------------------------


def test_size_probe_reads_only_expected_size_plus_one(tmp_path: Path) -> None:
    stored = tmp_path / "stored.bin"
    stored.write_bytes(b"0123456789")

    assert blob_service_module._read_size_probe(stored, 4) == b"01234"


class _ReadSizeSpyFile:
    """Wraps a real file handle, recording every ``read(size)`` argument.

    Lets a test prove a read path is genuinely chunked — never one big
    slurp — without needing a multi-hundred-MiB fixture to make the
    difference observable.
    """

    def __init__(self, handle) -> None:
        self._handle = handle
        self.requested_sizes: list[int] = []

    def read(self, size: int = -1) -> bytes:
        self.requested_sizes.append(size)
        return self._handle.read(size)


class TestReadBlobContentPrefixVerifiedStreaming:
    """read_blob_content_prefix_verified must stream + verify without holding
    the full blob in memory, mirroring read_blob_content's guards exactly.

    Finding B (memory half): a 100 MiB blob was fully materialized in RAM
    per selection just to serve an 8 KiB bounded preview, because the
    only way to verify the full-content hash was `storage.read_bytes()`.
    This method reads and hashes in bounded chunks instead.
    """

    @pytest.mark.asyncio
    async def test_reads_in_bounded_chunks_not_one_full_read(self, blob_service, session_id, monkeypatch, compose_context) -> None:
        # Shrink the chunk size so a modest fixture (20 KiB) still spans many
        # chunks — proves chunking structurally without a huge fixture.
        monkeypatch.setattr(blob_service_module, "_STREAM_CHUNK_BYTES", 4096)
        content = bytes(range(256)) * 80  # 20480 bytes, > 4096 * 4
        record = await blob_service.create_blob(
            session_id=session_id,
            filename="large.csv",
            content=content,
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )

        spies: list[_ReadSizeSpyFile] = []
        real_open = blob_service_module._open_custody_content

        @contextlib.contextmanager
        def spy_open(storage: Path, **identity: Any) -> Iterator[_ReadSizeSpyFile]:
            with real_open(storage, **identity) as handle:
                spies.append(_ReadSizeSpyFile(handle))
                yield spies[-1]

        monkeypatch.setattr(blob_service_module, "_open_custody_content", spy_open)

        prefix, verified_hash, total_size = await blob_service.read_blob_content_prefix_verified(
            record.id, prefix_bytes=100, session_operation_context=compose_context
        )

        assert prefix == content[:100]
        assert verified_hash == hashlib.sha256(content).hexdigest()
        assert verified_hash == record.content_hash
        assert total_size == len(content)

        assert len(spies) == 1
        sizes = spies[0].requested_sizes
        # More than one chunk read (proves streaming, not a single slurp),
        # and no single read() call requested more than the chunk bound.
        assert len(sizes) > 1
        assert all(size <= 4096 for size in sizes)

    @pytest.mark.asyncio
    async def test_rejects_pending_blob(self, blob_service, session_id, compose_context, db_engine) -> None:
        from elspeth.web.blobs.protocol import BlobStateError

        pending = _seed_pending_blob(db_engine, blob_service, session_id, "output.csv")
        Path(pending.storage_path).write_bytes(b"partial-content")

        with pytest.raises(BlobStateError):
            await blob_service.read_blob_content_prefix_verified(pending.id, prefix_bytes=8, session_operation_context=compose_context)

    @pytest.mark.asyncio
    async def test_rejects_ready_blob_with_missing_backing_file(self, blob_service, session_id, compose_context) -> None:
        from elspeth.web.blobs.protocol import BlobContentMissingError

        record = await blob_service.create_blob(
            session_id=session_id,
            filename="missing.csv",
            content=b"original-content",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        Path(record.storage_path).unlink()

        with pytest.raises(BlobContentMissingError, match="backing file"):
            await blob_service.read_blob_content_prefix_verified(record.id, prefix_bytes=8, session_operation_context=compose_context)

    @pytest.mark.asyncio
    async def test_translates_file_deleted_before_the_open(
        self,
        blob_service,
        session_id,
        monkeypatch,
        compose_context,
    ) -> None:
        from elspeth.web.blobs.protocol import BlobContentMissingError

        record = await blob_service.create_blob(
            session_id=session_id,
            filename="raced-delete.csv",
            content=b"original-content",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        target = Path(record.storage_path)
        real_open = os.open
        deleted = False

        def delete_then_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            nonlocal deleted
            if path == target.name and not deleted:
                deleted = True
                target.unlink()
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", delete_then_open)

        with pytest.raises(BlobContentMissingError, match="backing file"):
            await blob_service.read_blob_content_prefix_verified(record.id, prefix_bytes=8, session_operation_context=compose_context)

    @pytest.mark.asyncio
    async def test_detects_content_hash_mismatch_fail_closed(self, blob_service, session_id, compose_context) -> None:
        """Same Tier 1 fail-closed guarantee as read_blob_content: a tampered
        file must never be served, even for a bounded preview."""
        record = await blob_service.create_blob(
            session_id=session_id,
            filename="tampered.csv",
            content=b"original-content",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        Path(record.storage_path).write_bytes(b"tampered-content")

        with pytest.raises(BlobIntegrityError):
            await blob_service.read_blob_content_prefix_verified(record.id, prefix_bytes=8, session_operation_context=compose_context)

    @pytest.mark.asyncio
    async def test_prefix_shorter_than_content_still_verifies_full_hash(self, blob_service, session_id, compose_context) -> None:
        """The verified hash covers the FULL blob even though only a short
        prefix is retained — a partial digest could never validate the
        stored full-content hash."""
        content = b"0123456789" * 2000  # 20000 bytes
        record = await blob_service.create_blob(
            session_id=session_id,
            filename="big.csv",
            content=content,
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )

        prefix, verified_hash, total_size = await blob_service.read_blob_content_prefix_verified(
            record.id, prefix_bytes=8 * 1024, session_operation_context=compose_context
        )

        assert len(prefix) == 8 * 1024
        assert prefix == content[: 8 * 1024]
        assert total_size == len(content)
        assert verified_hash == content_hash(content)


class TestReadBlobPreviewLifecycleGuard:
    """The bounded preview shares read_blob_content's missing-file contract."""

    @pytest.mark.asyncio
    async def test_rejects_ready_blob_with_missing_backing_file(self, blob_service, session_id, compose_context) -> None:
        from elspeth.web.blobs.protocol import BlobContentMissingError

        record = await blob_service.create_blob(
            session_id=session_id,
            filename="missing.csv",
            content=b"original-content",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        Path(record.storage_path).unlink()

        with pytest.raises(BlobContentMissingError, match="backing file"):
            await blob_service.read_blob_preview(record.id, limit_bytes=8, session_operation_context=compose_context)

    @pytest.mark.asyncio
    async def test_translates_file_deleted_before_the_open(
        self,
        blob_service,
        session_id,
        monkeypatch,
        compose_context,
    ) -> None:
        from elspeth.web.blobs.protocol import BlobContentMissingError

        record = await blob_service.create_blob(
            session_id=session_id,
            filename="raced-delete.csv",
            content=b"original-content",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )
        target = Path(record.storage_path)
        real_open = os.open
        deleted = False

        def delete_then_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            nonlocal deleted
            if path == target.name and not deleted:
                deleted = True
                target.unlink()
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", delete_then_open)

        with pytest.raises(BlobContentMissingError, match="backing file"):
            await blob_service.read_blob_preview(record.id, limit_bytes=8, session_operation_context=compose_context)

    @pytest.mark.asyncio
    async def test_previews_bounded_prefix_and_flags_truncation(self, blob_service, session_id, compose_context) -> None:
        record = await blob_service.create_blob(
            session_id=session_id,
            filename="preview.csv",
            content=b"0123456789",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )

        data, truncated = await blob_service.read_blob_preview(record.id, limit_bytes=4, session_operation_context=compose_context)

        assert data == b"0123"
        assert truncated is True


# ---------------------------------------------------------------------------
# finalize_run_output_blobs — error path file cleanup (elspeth-0a2644dcb9)
# ---------------------------------------------------------------------------


class TestFinalizeRunOutputBlobsErrorCleanup:
    """Failed run outputs must not leave orphaned backing files.

    Bug: elspeth-0a2644dcb9 — finalize to "error" only updates metadata,
    leaving the backing file on disk while size_bytes=0 and content_hash=None.
    """

    @pytest.fixture()
    def run_env(self, blob_service, session_id, db_engine):
        """Set up a composition state and run, return (run_id, session_id_str)."""
        from elspeth.web.sessions.models import (
            composition_states_table,
            runs_table,
        )

        state_id = str(uuid4())
        session_id_str = str(session_id)
        run_id = str(uuid4())

        with db_engine.begin() as conn:
            conn.execute(
                composition_states_table.insert().values(
                    id=state_id,
                    session_id=session_id_str,
                    version=1,
                    is_valid=True,
                    # Plan §2294: every test-side direct composition_states
                    # insert must supply provenance after Task 3's CHECK
                    # constraint. ``session_seed`` is the broadened-semantics
                    # default for setup-only rows that don't model a real
                    # compose-loop transition.
                    provenance="session_seed",
                    created_at=datetime(2026, 1, 1, tzinfo=UTC),
                )
            )
            conn.execute(
                runs_table.insert().values(
                    id=run_id,
                    session_id=session_id_str,
                    state_id=state_id,
                    status="running",
                    started_at=datetime(2026, 1, 1, tzinfo=UTC),
                    rows_processed=0,
                    rows_failed=0,
                )
            )
        return UUID(run_id), session_id_str

    @pytest.mark.asyncio
    async def test_failure_deletes_backing_file(self, blob_service, session_id, db_engine, run_env) -> None:
        """When run fails, backing file must be deleted — not left orphaned."""
        from pathlib import Path as _Path

        run_id, _ = run_env

        execute = _execute_context(db_engine, session_id)
        pending = reserve_output_blob(blob_service, session_id, run_id, execute, filename="output.csv")

        # Simulate sink writing partial output before run failure
        storage = _Path(pending.storage_path)
        storage.write_bytes(b"partial-output-before-crash")
        assert storage.exists()

        result = await blob_service.finalize_run_output_blobs(run_id, success=False, session_operation_context=execute)
        assert len(result.finalized) == 1
        blob_result = result.finalized[0]
        assert blob_result.status == "error"

        # THE BUG: file must NOT exist after error finalization
        assert not storage.exists(), "Backing file still exists after error finalization — orphaned file will escape quota accounting"

        # Metadata must reflect no content — size_bytes=0, content_hash=None.
        # If these don't match, quota accounting diverges from filesystem.
        assert blob_result.size_bytes == 0, f"Expected size_bytes=0 for error blob, got {blob_result.size_bytes}"
        assert blob_result.content_hash is None, f"Expected content_hash=None for error blob, got {blob_result.content_hash}"

    @pytest.mark.asyncio
    async def test_failure_without_file_still_sets_error(self, blob_service, session_id, db_engine, run_env) -> None:
        """When run fails and no file was written, status is still error (no crash)."""
        run_id, _ = run_env

        execute = _execute_context(db_engine, session_id)
        pending = reserve_output_blob(blob_service, session_id, run_id, execute, filename="never-written.csv")

        result = await blob_service.finalize_run_output_blobs(run_id, success=False, session_operation_context=execute)
        assert len(result.finalized) == 1
        assert result.finalized[0].id == pending.id
        assert result.finalized[0].status == "error"


# ---------------------------------------------------------------------------
# Database-level integrity constraint — ck_blobs_ready_hash (elspeth-e435b147b7)
# ---------------------------------------------------------------------------


class TestBlobsReadyHashDBConstraint:
    """The DB refuses status='ready' rows without a content_hash.

    Service-level validation (``_finalize_reserved_blob`` on the upload path,
    the authority facet's ``mark_run_output_blob_ready`` on the run-output
    path) is the first line of defence, but the CHECK constraint in the
    current schema is the belt:
    even raw SQL / direct ORM writes that bypass the service cannot
    commit a violating row.
    """

    def test_inserting_ready_without_hash_raises(self, db_engine, session_id) -> None:
        """Direct INSERT violating the invariant is rejected at commit time."""
        from datetime import UTC, datetime

        from elspeth.web.sessions.models import blobs_table

        session_id_str = str(session_id)
        with pytest.raises(IntegrityError), db_engine.begin() as conn:
            conn.execute(
                blobs_table.insert().values(
                    id=str(uuid4()),
                    session_id=session_id_str,
                    filename="illegal.csv",
                    mime_type="text/csv",
                    size_bytes=1,
                    content_hash=None,  # <-- the violation
                    storage_path="/tmp/never",
                    created_at=datetime.now(UTC),
                    created_by="user",
                    status="ready",
                )
            )

    def test_inserting_pending_without_hash_is_allowed(self, db_engine, session_id) -> None:
        """Pending and error rows may carry NULL hashes — only 'ready' is constrained."""
        from datetime import UTC, datetime

        from elspeth.web.sessions.models import blobs_table

        session_id_str = str(session_id)
        with db_engine.begin() as conn:
            conn.execute(
                blobs_table.insert().values(
                    id=str(uuid4()),
                    session_id=session_id_str,
                    filename="pending.csv",
                    mime_type="text/csv",
                    size_bytes=0,
                    content_hash=None,
                    storage_path="/tmp/pending",
                    created_at=datetime.now(UTC),
                    created_by="pipeline",
                    status="pending",
                )
            )

    @pytest.mark.asyncio
    async def test_update_ready_hash_to_null_rejected(self, blob_service, db_engine, session_id, compose_context) -> None:
        """Can't bypass the guard by mutating an existing ready row."""
        from sqlalchemy import update

        from elspeth.web.sessions.models import blobs_table

        record = await blob_service.create_blob(
            session_id=session_id,
            filename="legit.csv",
            content=b"a,b,c\n1,2,3\n",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )

        with pytest.raises(IntegrityError), db_engine.begin() as conn:
            conn.execute(update(blobs_table).where(blobs_table.c.id == str(record.id)).values(content_hash=None))

    @pytest.mark.parametrize(
        "bad_hash",
        [
            "abc123",  # too short
            "a" * 63,  # off-by-one: 63 chars
            "a" * 65,  # off-by-one: 65 chars
            "A" * 64,  # uppercase
            "g" * 64,  # non-hex letter
            "a" * 63 + "Z",  # mostly-hex with one non-hex char
            "",  # empty
            "a" * 64 + "\n",  # trailing newline — ``^...$`` regex accepts this, ``fullmatch`` rejects
        ],
    )
    @pytest.mark.asyncio
    async def test_update_ready_hash_to_malformed_rejected(
        self, blob_service, db_engine, session_id, bad_hash: str, compose_context
    ) -> None:
        """Updating a ready row's hash to a malformed value is rejected.

        Both service-level write paths (``_finalize_reserved_blob`` and the
        authority facet's ``mark_run_output_blob_ready``) reject a malformed
        hash before SQL.  This test bypasses the
        service entirely and asserts the database CHECK is the second wall
        — so a future caller that builds an UPDATE statement directly (or
        a migration script that touches content_hash) cannot leave the row
        in a "ready but unverifiable" state.
        """
        from sqlalchemy import update

        from elspeth.web.sessions.models import blobs_table

        record = await blob_service.create_blob(
            session_id=session_id,
            filename="legit.csv",
            content=b"a,b,c\n1,2,3\n",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )

        with pytest.raises(IntegrityError), db_engine.begin() as conn:
            conn.execute(update(blobs_table).where(blobs_table.c.id == str(record.id)).values(content_hash=bad_hash))


# ---------------------------------------------------------------------------
# link_blob_to_run — runtime guard on BlobRunLinkDirection (elspeth-b6ac739b83)
# ---------------------------------------------------------------------------


class TestLinkBlobToRunDirectionGuard:
    """link_blob_to_run rejects direction values outside the Literal set."""

    @staticmethod
    def _make_run(db_engine, session_id: UUID) -> UUID:
        """Seed a composition state and run for FK satisfaction."""
        from elspeth.web.sessions.models import (
            composition_states_table,
            runs_table,
        )

        state_id = str(uuid4())
        run_id = str(uuid4())
        session_id_str = str(session_id)
        now = datetime.now(UTC)
        with db_engine.begin() as conn:
            conn.execute(
                composition_states_table.insert().values(
                    id=state_id,
                    session_id=session_id_str,
                    version=1,
                    is_valid=True,
                    # Plan §2294: setup-only row; provenance required.
                    provenance="session_seed",
                    created_at=now,
                )
            )
            conn.execute(
                runs_table.insert().values(
                    id=run_id,
                    session_id=session_id_str,
                    state_id=state_id,
                    status="running",
                    started_at=now,
                    rows_processed=0,
                    rows_failed=0,
                )
            )
        return UUID(run_id)

    @pytest.mark.asyncio
    async def test_rejects_invalid_direction(self, blob_service, session_id, db_engine, compose_context) -> None:
        """A typo'd direction must raise RuntimeError before touching the DB.

        Mirrors finalize_blob's invariant: the Literal alias narrows
        static callers, but the runtime guard catches dynamic / untyped
        call sites.  RuntimeError is the crash-not-suppress classification
        for "caller passed a value outside the Literal set."
        """
        run_id = self._make_run(db_engine, session_id)
        blob = await blob_service.create_blob(
            session_id=session_id,
            filename="input.csv",
            content=b"a,b,c\n1,2,3\n",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )

        with pytest.raises(RuntimeError, match="Invalid link direction"):
            await blob_service.link_blob_to_run(
                blob_id=blob.id,
                run_id=run_id,
                direction="inout",
                session_operation_context=_execute_context(db_engine, session_id),
            )

    @pytest.mark.asyncio
    async def test_accepts_input_and_output(self, blob_service, session_id, db_engine, compose_context) -> None:
        """Positive control: both valid directions commit without error."""
        run_id = self._make_run(db_engine, session_id)
        blob = await blob_service.create_blob(
            session_id=session_id,
            filename="input.csv",
            content=b"a,b,c\n1,2,3\n",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )

        await blob_service.link_blob_to_run(blob.id, run_id, "input", session_operation_context=_execute_context(db_engine, session_id))
        await blob_service.link_blob_to_run(blob.id, run_id, "output", session_operation_context=_execute_context(db_engine, session_id))

        links = await blob_service.get_blob_run_links(blob.id)
        directions = sorted(link.direction for link in links)
        assert directions == ["input", "output"]

    @pytest.mark.asyncio
    async def test_duplicate_same_direction_link_is_idempotent(self, blob_service, session_id, db_engine, compose_context) -> None:
        """A source bind and inline-content ref can share the same input blob."""
        run_id = self._make_run(db_engine, session_id)
        blob = await blob_service.create_blob(
            session_id=session_id,
            filename="prompt.csv",
            content=b"prompt",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )

        await blob_service.link_blob_to_run(blob.id, run_id, "input", session_operation_context=_execute_context(db_engine, session_id))
        await blob_service.link_blob_to_run(blob.id, run_id, "input", session_operation_context=_execute_context(db_engine, session_id))

        links = await blob_service.get_blob_run_links(blob.id)
        assert [(link.run_id, link.direction) for link in links] == [(run_id, "input")]


class TestLinkBlobToRunSessionGuard:
    """link_blob_to_run must reject cross-session references at the write boundary."""

    @pytest.mark.asyncio
    async def test_rejects_cross_session_link(self, blob_service, session_id, db_engine, compose_context) -> None:
        """Blob and run from different sessions must not be linkable."""
        session_b = UUID(str(uuid4()))
        now = datetime.now(UTC)
        with db_engine.begin() as conn:
            ensure_test_identity(conn, identity_id="test-user-b")
            conn.execute(
                sessions_table.insert().values(
                    id=str(session_b),
                    user_id="test-user-b",
                    auth_provider_type="local",
                    title="Session B",
                    created_at=now,
                    updated_at=now,
                )
            )

        foreign_run_id = TestLinkBlobToRunDirectionGuard._make_run(db_engine, session_b)
        blob = await blob_service.create_blob(
            session_id=session_id,
            filename="input.csv",
            content=b"a,b,c\n1,2,3\n",
            mime_type="text/csv",
            created_by="user",
            session_operation_context=compose_context,
            origin=UserRequest(),
        )

        # Internal callers must never link an owned blob to another session's run.
        with pytest.raises(RuntimeError, match="cross-session reference is a contract violation"):
            await blob_service.link_blob_to_run(
                blob.id, foreign_run_id, "input", session_operation_context=_execute_context(db_engine, session_id)
            )

        assert await blob_service.get_blob_run_links(blob.id) == []


# ---------------------------------------------------------------------------
# Tier-1 read guards — audit-trail integrity for DB-sourced rows
# ---------------------------------------------------------------------------


class TestRowToRecordTierOneGuards:
    """Tier-1 read guards in ``_row_to_record`` / ``_row_to_link_record``.

    Context
    -------
    ``BlobRecord.status``, ``BlobRecord.created_by``, ``BlobRecord.mime_type``,
    and ``BlobRunLinkRecord.direction`` are declared as closed ``Literal``
    types. The write paths enforce this via CHECK constraints
    (``ck_blobs_status``, ``ck_blobs_created_by``, ``ck_blob_run_links_direction``)
    and an ``ALLOWED_MIME_TYPES`` membership check at create time.

    The read paths add a second line of defence: assertions inside
    ``_row_to_record`` / ``_row_to_link_record`` that crash if a row ever
    reaches Python with a value outside the declared enum. This matters
    because CHECK constraints can be bypassed by:

    - Direct driver writes (raw SQL, another service writing to the file)
    - A migration bug that drops or loosens the constraint
    - ``PRAGMA ignore_check_constraints`` during maintenance
    - Binary corruption of the sqlite file

    Without the Python-side guard, the returned ``BlobRecord`` would carry
    a ``status`` value that is a lie about its static type, and the
    audit trail would confidently return fabricated data.

    These tests synthesise raw row-like objects (``SimpleNamespace``) and
    feed them through the private helpers to confirm the guard trips. The
    tests deliberately do *not* route through the DB — the point is that
    even a row that somehow slipped past the write-side constraints is
    caught at the read boundary. If anyone weakens the guards (deletes an
    assertion, loosens a membership set, swaps ``in`` for an always-true
    comparison), these tests will fail.

    Note on ``python -O``: the guards are implemented with explicit
    ``raise AuditIntegrityError(...)`` (not ``assert``) so they survive
    optimised interpreter execution.  The Tier-1 DB-corruption contract
    is AuditIntegrityError; tests below pin that type so a silent
    downgrade back to ``assert`` (which ``-O`` strips) would fail here.
    """

    @staticmethod
    def _fake_blob_row(**overrides) -> SimpleNamespace:
        """Build a SQLAlchemy-Row-shaped stand-in with valid defaults.

        Any field can be overridden to force the guard under test.
        """
        defaults = {
            "id": str(uuid4()),
            "session_id": str(uuid4()),
            "filename": "data.csv",
            "mime_type": "text/csv",
            "size_bytes": 42,
            "content_hash": hashlib.sha256(b"x").hexdigest(),
            "storage_path": "/tmp/blobs/x.csv",
            "created_at": datetime.now(UTC),
            "created_by": "user",
            "source_description": None,
            "status": "ready",
            # Inline-blob provenance defaults (Phase 5a Task 2.5): the
            # synthetic row mirrors a verbatim row produced by the
            # user-upload write path (creation_modality='verbatim',
            # everything else NULL).
            "creation_modality": "verbatim",
            "created_from_message_id": None,
            "creating_model_identifier": None,
            "creating_model_version": None,
            "creating_provider": None,
            "creating_composer_skill_hash": None,
            "creating_arguments_hash": None,
        }
        defaults.update(overrides)
        return SimpleNamespace(**defaults)

    @staticmethod
    def _fake_link_row(**overrides) -> SimpleNamespace:
        defaults = {
            "blob_id": str(uuid4()),
            "run_id": str(uuid4()),
            "direction": "input",
        }
        defaults.update(overrides)
        return SimpleNamespace(**defaults)

    # ---- positive control -------------------------------------------------

    def test_valid_row_returns_record(self, blob_service) -> None:
        """Positive control: a row with all-valid values round-trips.

        Without this, a bug that makes every row fail would be
        indistinguishable from the guard tripping correctly.
        """
        row = self._fake_blob_row()
        record = blob_service._row_to_record(row)
        assert record.status == "ready"
        assert record.created_by == "user"
        assert record.mime_type == "text/csv"

    def test_valid_link_row_returns_record(self, blob_service) -> None:
        row = self._fake_link_row(direction="output")
        record = blob_service._row_to_link_record(row)
        assert record.direction == "output"

    # ---- status guard -----------------------------------------------------

    def test_status_outside_enum_trips_guard(self, blob_service) -> None:
        """A tampered/corrupt row with ``status`` outside BLOB_STATUSES
        must crash with a Tier-1 assertion message before the BlobRecord
        is constructed with the lie."""
        row = self._fake_blob_row(status="corrupted")
        with pytest.raises(AuditIntegrityError, match=r"Tier 1: blobs\.status is 'corrupted'"):
            blob_service._row_to_record(row)

    def test_status_none_trips_guard(self, blob_service) -> None:
        """NULL status — e.g. from a dropped NOT NULL + DEFAULT during
        migration — is outside the enum and must crash."""
        row = self._fake_blob_row(status=None)
        with pytest.raises(AuditIntegrityError, match=r"Tier 1: blobs\.status"):
            blob_service._row_to_record(row)

    # ---- created_by guard ------------------------------------------------

    def test_created_by_outside_enum_trips_guard(self, blob_service) -> None:
        """An attacker who inserted a row directly (bypassing CHECK) with
        ``created_by = 'root'`` would otherwise surface as a valid record
        whose audit attribution is fabricated."""
        row = self._fake_blob_row(created_by="root")
        with pytest.raises(AuditIntegrityError, match=r"Tier 1: blobs\.created_by is 'root'"):
            blob_service._row_to_record(row)

    def test_created_by_empty_string_trips_guard(self, blob_service) -> None:
        row = self._fake_blob_row(created_by="")
        with pytest.raises(AuditIntegrityError, match=r"Tier 1: blobs\.created_by"):
            blob_service._row_to_record(row)

    # ---- mime_type guard -------------------------------------------------

    def test_mime_type_outside_allowlist_trips_guard(self, blob_service) -> None:
        """A row with an unallowed MIME type (e.g. ``application/x-sh``) must
        crash — the allowlist exists to constrain what the composer/pipeline
        layer will accept, and a laundered MIME would silently bypass it."""
        row = self._fake_blob_row(mime_type="application/x-sh")
        with pytest.raises(AuditIntegrityError, match=r"Tier 1: blobs\.mime_type is 'application/x-sh'"):
            blob_service._row_to_record(row)

    def test_mime_type_case_mismatch_trips_guard(self, blob_service) -> None:
        """Membership in ``ALLOWED_MIME_TYPES`` is case-sensitive by
        construction (the Literal values are lowercase). A row with
        ``TEXT/CSV`` has the wrong casing and must be rejected — not
        coerced, because coercion at the Tier-1 boundary is forbidden."""
        row = self._fake_blob_row(mime_type="TEXT/CSV")
        with pytest.raises(AuditIntegrityError, match=r"Tier 1: blobs\.mime_type"):
            blob_service._row_to_record(row)

    # ---- direction guard -------------------------------------------------

    def test_link_direction_outside_enum_trips_guard(self, blob_service) -> None:
        """``BlobRunLinkRecord.direction`` is typed as the Literal pair
        ``('input', 'output')``. A row with ``direction='inout'`` (the exact
        value the write-side test rejects) must also be rejected on read."""
        row = self._fake_link_row(direction="inout")
        with pytest.raises(AuditIntegrityError, match=r"Tier 1: blob_run_links\.direction is 'inout'"):
            blob_service._row_to_link_record(row)

    def test_link_direction_none_trips_guard(self, blob_service) -> None:
        row = self._fake_link_row(direction=None)
        with pytest.raises(AuditIntegrityError, match=r"Tier 1: blob_run_links\.direction"):
            blob_service._row_to_link_record(row)

    # ---- guard-fires-before-record-construction --------------------------

    def test_bad_status_crashes_before_uuid_parse(self, blob_service) -> None:
        """The Tier-1 guard must fire before any field coercion (e.g.
        ``UUID(row.id)``). This pins the guard's position at the top of
        ``_row_to_record`` — a refactor that moves assertions after the
        ``BlobRecord(...)`` call would pass through a fabricated record to
        anything that catches the later error."""
        # ``id`` is a non-parseable string; if the guard were moved, the
        # UUID constructor would raise ValueError first and mask the
        # tampered-status condition.
        row = self._fake_blob_row(status="corrupted", id="not-a-uuid")
        with pytest.raises(AuditIntegrityError, match=r"Tier 1: blobs\.status"):
            blob_service._row_to_record(row)

    def test_bad_direction_crashes_before_uuid_parse(self, blob_service) -> None:
        row = self._fake_link_row(direction="inout", blob_id="not-a-uuid")
        with pytest.raises(AuditIntegrityError, match=r"Tier 1: blob_run_links\.direction"):
            blob_service._row_to_link_record(row)


class TestReadBlobContentCustodyLock:
    """Content reads must serialize with the same-session custody lock.

    Blob mutation swaps/tombstones the storage file inside its custody
    transaction before commit; an unlocked reader can pair one version's
    row with another version's bytes and escalate a false-positive
    ``BlobIntegrityError`` / ``BlobContentMissingError``
    (elspeth-3d1d1fcb6c).  The observable contract: a content read must
    block while the session custody lock is held.
    """

    def test_read_blob_content_waits_for_session_custody_lock(self, tmp_path) -> None:
        from elspeth.web.sessions.locking import locked_session_transaction

        engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
        initialize_session_schema(engine)
        service = BlobServiceImpl(engine, tmp_path)

        sid = str(uuid4())
        blob_id = str(uuid4())
        now = datetime.now(UTC)
        content = b"custody-locked-bytes"
        storage_dir = tmp_path / "blobs" / sid
        storage_dir.mkdir(parents=True)
        storage_path = storage_dir / f"{blob_id}_data.csv"
        storage_path.write_bytes(content)
        with engine.begin() as conn:
            ensure_test_identity(conn, identity_id="test-user")
            conn.execute(
                sessions_table.insert().values(
                    id=sid,
                    user_id="test-user",
                    auth_provider_type="local",
                    title="Custody lock",
                    created_at=now,
                    updated_at=now,
                )
            )
            conn.execute(
                blobs_table.insert().values(
                    id=blob_id,
                    session_id=sid,
                    filename="data.csv",
                    mime_type="text/csv",
                    size_bytes=len(content),
                    content_hash=hashlib.sha256(content).hexdigest(),
                    storage_path=str(storage_path),
                    created_at=now,
                    created_by="user",
                    source_description=None,
                    status="ready",
                )
            )
        # The read runs under this engine's own session fence; the fixture
        # context belongs to a different engine and would read as "missing".
        compose_context = seed_live_compose_context(engine, sid)

        lock_held = threading.Event()
        release = threading.Event()
        read_done = threading.Event()
        results: list[bytes] = []
        failures: list[BaseException] = []

        def hold_custody_lock() -> None:
            try:
                with locked_session_transaction(engine, sid):
                    lock_held.set()
                    if not release.wait(timeout=90):
                        raise TimeoutError("custody lock holder was never released")
            except BaseException as exc:  # pragma: no cover - failure diagnostics
                failures.append(exc)
                lock_held.set()

        def reader() -> None:
            try:
                results.append(asyncio.run(service.read_blob_content(UUID(blob_id), session_operation_context=compose_context)))
            except BaseException as exc:  # pragma: no cover - failure diagnostics
                failures.append(exc)
            finally:
                read_done.set()

        holder = threading.Thread(target=hold_custody_lock, name="custody-lock-holder")
        holder.start()
        assert lock_held.wait(timeout=60)
        reader_thread = threading.Thread(target=reader, name="blob-reader")
        reader_thread.start()
        try:
            assert not read_done.wait(timeout=1.0), (
                "read_blob_content returned while the session custody lock was held; "
                "an unlocked reader can pair one blob version's row with another version's bytes"
            )
        finally:
            release.set()
            holder.join(timeout=10)
            reader_thread.join(timeout=10)

        assert read_done.wait(timeout=60)
        assert failures == []
        assert results == [content]
