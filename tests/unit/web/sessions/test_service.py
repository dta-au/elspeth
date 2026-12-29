"""Tests for SessionServiceImpl -- CRUD, state versioning, active run enforcement."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
import threading
import time
import traceback
import uuid
from dataclasses import replace
from datetime import UTC, datetime

import pytest
import structlog
from sqlalchemy import delete, event, func, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import StaticPool

from elspeth.contracts.composer_llm_audit import ComposerLLMCall, ComposerLLMCallStatus
from elspeth.contracts.errors import AuditIntegrityError
from elspeth.contracts.freeze import deep_thaw
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.composer.audit import llm_call_audit_envelope
from elspeth.web.composer.llm_response_parsing import build_llm_call_record
from elspeth.web.coordination.composer_operation_authority import ComposerAsyncOperationAuthority
from elspeth.web.coordination.contracts import SessionOperationFenceLost
from elspeth.web.execution.schemas import (
    RunAccounting,
    RunAccountingIntegrity,
    RunAccountingRouting,
    RunAccountingSource,
    RunAccountingTokens,
    RunStatusResponse,
)
from elspeth.web.sessions.archive_quarantine import archive_quarantine_paths, list_archive_quarantine_manifests
from elspeth.web.sessions.composer_operations import (
    ComposerOperationConflictError,
    ComposerOperationPreconditionRefused,
    ComposerOperationRunning,
    composer_operation_request_hash,
)
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.graph_recovery import read_editable_checkpoint
from elspeth.web.sessions.locking import locked_session_transaction
from elspeth.web.sessions.models import (
    blobs_table,
    chat_messages_table,
    composer_completion_events_table,
    composition_states_table,
    message_ingress_receipts_table,
    run_events_table,
    runs_table,
    sessions_table,
    token_usage_ledger_table,
)
from elspeth.web.sessions.protocol import (
    LANDSCAPE_RECONCILIATION_ABSENT_SUFFIX,
    LANDSCAPE_RECONCILIATION_COMPLETE_SUFFIX,
    LANDSCAPE_RECONCILIATION_PENDING_SUFFIX,
    ChatMessageRecord,
    CompositionStateData,
    CompositionStateNotFoundError,
    CompositionStateRecord,
    CompositionValidationError,
    IllegalRunTransitionError,
    MessageIngressFresh,
    RunAlreadyActiveError,
    RunDiagnosticsAuditAuthority,
    RunDiagnosticsAuditDraft,
    RunDiagnosticsAuthorityLostError,
    RunNotFoundError,
    RunRecord,
    SessionNotFoundError,
    SessionRecord,
)
from elspeth.web.sessions.routes._helpers import _persist_run_diagnostics_llm_calls
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.schemas import SendMessageRequest
from elspeth.web.sessions.service import QuarantineCleanupError
from elspeth.web.sessions.state_envelope import envelope_state_column
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from elspeth.web.sessions.transcript_reads import validate_transcript_private_custody
from tests.fixtures.identities import ensure_test_identity, grant_test_pipeline_user
from tests.fixtures.stored_run_events import progress
from tests.helpers.session_fences import acquire_compose_context, seed_session_operation_fence
from tests.unit.web.sessions.session_test_authority import FencedSessionServiceHarness


@pytest.fixture
def engine():
    """Create an in-memory SQLite engine with all tables.

    Uses StaticPool so that run_in_executor threads share the same
    in-memory database connection.
    """
    eng = create_session_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    initialize_session_schema(eng)
    with eng.begin() as conn:
        ensure_test_identity(conn, identity_id="alice")
        ensure_test_identity(conn, identity_id="bob")
    return eng


@pytest.fixture
def service(engine):
    """Create a SessionServiceImpl backed by the in-memory engine."""
    return FencedSessionServiceHarness(
        engine,
        telemetry=build_sessions_telemetry(),
        log=structlog.get_logger("test"),
    )


def _llm_call_record(*, started_at: datetime = datetime(2026, 9, 13, tzinfo=UTC)) -> ComposerLLMCall:
    return build_llm_call_record(
        model_requested="test/model",
        messages=[{"role": "user", "content": "prompt"}],
        tools=None,
        status=ComposerLLMCallStatus.SUCCESS,
        started_at=started_at,
        started_ns=time.monotonic_ns(),
        temperature=None,
        seed=None,
    )


def _llm_call_envelope() -> dict[str, object]:
    """A real ``llm_call_audit`` envelope: the Task I1 ledger adapter reads every call field the writer emits."""
    return llm_call_audit_envelope(_llm_call_record())


def _ready_blob(session_id: uuid.UUID, number: int) -> dict[str, object]:
    return {
        "id": str(uuid.uuid4()),
        "session_id": str(session_id),
        "filename": f"file-{number}.txt",
        "mime_type": "text/plain",
        "size_bytes": 1,
        "content_hash": f"{number + 1:064x}",
        "storage_path": f"stored/file-{number}.txt",
        "created_at": datetime.now(UTC),
        "created_by": "user",
        "status": "ready",
        "creation_modality": "verbatim",
    }


class TestSessionCRUD:
    """Tests for session create, get, list, and archive."""

    @pytest.mark.asyncio
    async def test_create_session(self, service) -> None:
        session = await service.create_session("alice", "My Session", "local")
        assert isinstance(session, SessionRecord)
        assert session.user_id == "alice"
        assert session.auth_provider_type == "local"
        assert session.title == "My Session"
        assert isinstance(session.id, uuid.UUID)
        assert isinstance(session.created_at, datetime)

    @pytest.mark.asyncio
    async def test_get_session(self, service) -> None:
        created = await service.create_session("alice", "Test", "local")
        fetched = await service.get_session(created.id)
        assert fetched.id == created.id
        assert fetched.user_id == "alice"
        assert fetched.title == "Test"

    @pytest.mark.asyncio
    async def test_update_session_title_persists_and_refreshes_timestamp(self, service) -> None:
        created = await service.create_session("alice", "Test", "local")

        updated = await service.update_session_title(created.id, "Renamed pipeline")

        assert updated.id == created.id
        assert updated.title == "Renamed pipeline"
        assert updated.updated_at >= created.updated_at
        fetched = await service.get_session(created.id)
        assert fetched.title == "Renamed pipeline"

    @pytest.mark.asyncio
    async def test_get_session_not_found_raises(self, service) -> None:
        with pytest.raises(SessionNotFoundError, match="not found"):
            await service.get_session(uuid.uuid4())

    @pytest.mark.asyncio
    async def test_list_sessions_user_scoped(self, service) -> None:
        await service.create_session("alice", "Session A", "local")
        await service.create_session("alice", "Session B", "local")
        await service.create_session("bob", "Session C", "local")

        alice_sessions = await service.list_sessions("alice", "local")
        assert len(alice_sessions) == 2
        assert all(s.user_id == "alice" for s in alice_sessions)

        bob_sessions = await service.list_sessions("bob", "local")
        assert len(bob_sessions) == 1

    @pytest.mark.asyncio
    async def test_list_sessions_ordered_by_updated_at_desc(self, service) -> None:
        s1 = await service.create_session("alice", "First", "local")
        await service.create_session("alice", "Second", "local")
        # Add a message to s1 to update its updated_at
        await service.add_message(s1.id, "user", "hello", writer_principal="route_user_message")

        sessions = await service.list_sessions("alice", "local")
        # s1 should be first (most recently updated)
        assert sessions[0].id == s1.id

    @pytest.mark.asyncio
    @pytest.mark.parametrize("session_count", [1, 50])
    async def test_user_blob_content_hashes_use_one_statement(self, engine, service, session_count: int) -> None:
        sessions = [await service.create_session("alice", f"Session {number}", "local") for number in range(session_count)]
        rows = [_ready_blob(session.id, number) for number, session in enumerate(sessions)]
        with engine.begin() as conn:
            conn.execute(insert(blobs_table), rows)
            conn.execute(update(sessions_table).where(sessions_table.c.id == str(sessions[0].id)).values(archived_at=datetime.now(UTC)))
        statements: list[str] = []

        def record_statement(_conn, _cursor, statement, _parameters, _context, _many) -> None:
            statements.append(statement)

        event.listen(engine, "before_cursor_execute", record_statement)
        try:
            content_hashes = await service.list_user_blob_content_hashes("alice", "local")
        finally:
            event.remove(engine, "before_cursor_execute", record_statement)

        assert content_hashes == frozenset(row["content_hash"] for row in rows)
        assert statements[0] == "BEGIN"  # a read takes no write lock
        assert [statement.split()[0] for statement in statements[1:]] == ["SELECT"]

    @pytest.mark.asyncio
    async def test_archive_session_deletes_unrun_session(self, service) -> None:
        session = await service.create_session("alice", "To Archive", "local")
        await service.add_message(session.id, "user", "hello", writer_principal="route_user_message")
        await service.archive_session(session.id)

        with pytest.raises(SessionNotFoundError):
            await service.get_session(session.id)

        messages = await service.get_messages(session.id)
        assert len(messages) == 0

    @pytest.mark.asyncio
    async def test_archive_session_hides_session_with_durable_completion_history(self, engine, service) -> None:
        session = await service.create_session("alice", "To Archive", "local")
        await service.add_message(session.id, "user", "hello", writer_principal="route_user_message")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        with engine.begin() as conn:
            conn.execute(
                insert(composer_completion_events_table).values(
                    id=str(uuid.uuid4()),
                    session_id=str(session.id),
                    composition_state_id=str(state.id),
                    event_type="export_yaml",
                    actor="user:alice",
                    created_at=datetime.now(UTC),
                )
            )

        await service.archive_session(session.id)

        archived = await service.get_session(session.id)
        assert archived.archived_at is not None

        visible_sessions = await service.list_sessions("alice", "local")
        assert [s.id for s in visible_sessions] == []

        archived_sessions = await service.list_sessions("alice", "local", include_archived=True)
        assert [s.id for s in archived_sessions] == [session.id]

        messages = await service.get_messages(session.id)
        assert len(messages) == 1
        with engine.begin() as conn:
            remaining_completion_events = conn.execute(
                select(composer_completion_events_table).where(composer_completion_events_table.c.session_id == str(session.id))
            ).all()
        assert len(remaining_completion_events) == 1

    @pytest.mark.asyncio
    async def test_archive_session_deletes_blob_directory(self, engine, tmp_path) -> None:
        """Archiving a session removes its blob directory from the filesystem."""
        data_dir = tmp_path / "data"
        data_dir.mkdir()

        service_with_dir = FencedSessionServiceHarness(
            engine,
            data_dir=data_dir,
            telemetry=build_sessions_telemetry(),
            log=structlog.get_logger("test"),
        )

        session = await service_with_dir.create_session("alice", "Blob Session", "local")
        sid = str(session.id)

        # Create blob directory with a file (simulating stored blobs)
        blob_dir = data_dir / "blobs" / sid
        blob_dir.mkdir(parents=True)
        (blob_dir / "some-blob_data.csv").write_text("col1\nval1")
        assert blob_dir.is_dir()

        await service_with_dir.archive_session(session.id)

        # Blob directory should be cleaned up
        assert not blob_dir.exists()

        # Session should be gone
        with pytest.raises(SessionNotFoundError):
            await service_with_dir.get_session(session.id)

    @pytest.mark.asyncio
    async def test_archive_session_preserves_quarantine_and_raises_when_post_commit_purge_fails(
        self,
        engine,
        tmp_path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Post-commit blob purge failure must stay visible to the operator.

        The session delete has already committed by the time the filesystem purge
        runs. If purge fails, the staged directory remains a recoverable
        quarantine path and a named audit exception states that the session
        delete committed before cleanup failed.
        """
        data_dir = tmp_path / "data"
        data_dir.mkdir()

        service_with_dir = FencedSessionServiceHarness(
            engine,
            data_dir=data_dir,
            telemetry=build_sessions_telemetry(),
            log=structlog.get_logger("test"),
        )

        session = await service_with_dir.create_session("alice", "Blob Session", "local")
        sid = str(session.id)
        blob_dir = data_dir / "blobs" / sid
        blob_dir.mkdir(parents=True)
        blob_file = blob_dir / "some-blob_data.csv"
        blob_file.write_text("col1\nval1")

        def fail_rmtree(_path: object) -> None:
            raise OSError(errno.EACCES, "permission denied removing staged blob directory", str(blob_dir))

        class _FailingRmtreeShutil:
            """Stand-in for the ``shutil`` name as seen from inside
            ``elspeth.web.sessions.archive_quarantine`` (where the purge now
            lives), scoped to that module only.

            ``monkeypatch.setattr("...service.shutil.rmtree", ...)`` would
            resolve ``...service.shutil`` to the *real* ``shutil`` module
            (Python modules are process-wide singletons; the service module
            merely imports the same object everyone else does) and replace
            ``shutil.rmtree`` for the whole process during the test.
            Rebinding the ``shutil`` *name inside the service module's own
            namespace* keeps the failure local to the code path under test;
            the service path under test only requires ``shutil.rmtree``.
            """

            rmtree = staticmethod(fail_rmtree)

        monkeypatch.setattr("elspeth.web.sessions.archive_quarantine.shutil", _FailingRmtreeShutil())

        from structlog.testing import capture_logs

        with (
            capture_logs() as records,
            pytest.raises(QuarantineCleanupError, match=r"archive committed.*quarantine cleanup remains pending") as exc_info,
        ):
            await service_with_dir.archive_session(session.id)

        # Ratified redaction contract (platform fec6a4f32; testcontainer twin
        # test_postgres_postcommit_purge_failure_remains_discoverable): the
        # exception, however it is rendered — message, notes, the full chained
        # traceback — never carries the filesystem detail. The 2026-08-31 sweep
        # (7b402f716) transplanted ``from cleanup_exc`` back over ``from None``
        # citing a runbook that does not exist in the tree (elspeth-ada35955b6).
        rendered = "\n".join((str(exc_info.value), "".join(traceback.format_exception(exc_info.value))))
        assert "permission denied removing staged blob directory" not in rendered
        assert str(data_dir) not in rendered
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__suppress_context__ is True

        # The causal fact is discoverable on the SERVICE LOG, as structured
        # fields the operator can act on — never the exception's own text and
        # never a path (the quarantine obligation is located from the identity).
        cleanup_records = [r for r in records if r["event"] == "session_archive_quarantine_cleanup_failed"]
        assert len(cleanup_records) == 1
        (record,) = cleanup_records
        assert record["log_level"] == "error"
        assert record["session_id"] == str(session.id)
        assert isinstance(record["operation_id"], str) and uuid.UUID(record["operation_id"])
        assert isinstance(record["operation_epoch"], int)
        # errno.EACCES materialises as the PermissionError subclass — the type
        # name is a safe operator fact; the message and filename are not logged.
        assert record["error_type"] == "PermissionError"
        assert record["errno"] == errno.EACCES
        assert record["strerror"] == os.strerror(errno.EACCES)
        assert set(record) == {
            "event",
            "log_level",
            "session_id",
            "operation_id",
            "operation_epoch",
            "error_type",
            "errno",
            "strerror",
        }
        for emitted in records:
            flattened = repr(emitted)
            assert "permission denied removing staged blob directory" not in flattened
            assert str(data_dir) not in flattened

        with pytest.raises(SessionNotFoundError):
            await service_with_dir.get_session(session.id)

        assert not blob_dir.exists()
        # The archive quarantine is an exact per-operation obligation
        # (.archive_quarantine/v1/<session>/<epoch>-<operation>/payload); the
        # staged payload must survive the failed purge byte-for-byte.
        (manifest,) = list_archive_quarantine_manifests(data_dir, session.id)
        assert manifest.identity.session_id == session.id
        assert manifest.source_present is True
        payload_dir = archive_quarantine_paths(data_dir, manifest.identity).payload
        assert payload_dir.is_dir()
        assert (payload_dir / blob_file.name).read_text() == "col1\nval1"


class TestRunEvents:
    @pytest.mark.asyncio
    async def test_append_and_list_run_events_preserves_order_and_payload(self, service, engine) -> None:
        session_id = uuid.uuid4()
        state_id = uuid.uuid4()
        run_id = uuid.uuid4()
        created_at = datetime.now(UTC)
        with engine.begin() as conn:
            conn.execute(
                insert(sessions_table).values(
                    id=str(session_id),
                    user_id="alice",
                    title="Run events",
                    created_at=created_at,
                    updated_at=created_at,
                )
            )
            seed_session_operation_fence(conn, session_id, owner_instance_id=service.session_operation_owner_instance_id)
            conn.execute(
                insert(composition_states_table).values(
                    id=str(state_id),
                    session_id=str(session_id),
                    version=1,
                    is_valid=True,
                    provenance="session_seed",
                    created_at=created_at,
                )
            )
            conn.execute(
                insert(runs_table).values(
                    id=str(run_id),
                    session_id=str(session_id),
                    state_id=str(state_id),
                    status="running",
                    started_at=created_at,
                    rows_processed=0,
                    rows_failed=0,
                )
            )

        await service.append_run_event(
            run_id=run_id,
            timestamp=created_at,
            event_type="progress",
            data=progress(1).model_dump(mode="json"),
        )
        await service.append_run_event(
            run_id=run_id,
            timestamp=created_at,
            event_type="error",
            data={"message": "bad row", "node_id": None, "row_id": None},
        )
        await service.append_run_event(
            run_id=run_id,
            timestamp=created_at,
            event_type="failed",
            data={"status": "failed", "detail": "boom", "node_id": None},
        )

        records = await service.list_run_events(run_id)

        assert [record.event_type for record in records] == ["progress", "error", "failed"]
        assert [record.sequence for record in records] == [1, 2, 3]
        assert records[0].data == progress(1).model_dump(mode="json")
        assert records[1].data["message"] == "bad row"
        assert records[2].data["detail"] == "boom"
        with engine.connect() as conn:
            assert conn.execute(select(run_events_table.c.id)).fetchall()
        with engine.begin() as conn:
            conn.execute(
                update(run_events_table).where(run_events_table.c.id == str(records[2].id)).values(data={"detail": "boom", "node_id": None})
            )
        with pytest.raises(AuditIntegrityError, match=r"run_events\.data"):
            await service.list_run_events(run_id)
        assert await service.list_run_events(uuid.uuid4()) == []


class TestMessagePersistence:
    """Tests for chat message add and retrieval."""

    @pytest.mark.asyncio
    async def test_add_and_get_messages(self, service) -> None:
        session = await service.create_session("alice", "Chat", "local")
        msg1 = await service.add_message(session.id, "user", "Hello", writer_principal="route_user_message")
        await service.add_message(session.id, "assistant", "Hi there", writer_principal="compose_loop")

        assert isinstance(msg1, ChatMessageRecord)
        assert msg1.role == "user"
        assert msg1.content == "Hello"

        messages = await service.get_messages(session.id)
        assert len(messages) == 2
        assert messages[0].role == "user"
        assert messages[1].role == "assistant"

    @pytest.mark.asyncio
    async def test_messages_ordered_by_created_at_asc(self, service) -> None:
        session = await service.create_session("alice", "Chat", "local")
        await service.add_message(session.id, "user", "First", writer_principal="route_user_message")
        await service.add_message(session.id, "assistant", "Second", writer_principal="compose_loop")
        await service.add_message(session.id, "user", "Third", writer_principal="route_user_message")

        messages = await service.get_messages(session.id)
        assert [m.content for m in messages] == ["First", "Second", "Third"]

    @pytest.mark.asyncio
    async def test_add_message_with_tool_calls(self, service) -> None:
        session = await service.create_session("alice", "Chat", "local")
        tool_calls_data = [
            {
                "id": "call-1",
                "type": "function",
                "strict_sent": None,
                "wire_conformant": None,
                "function": {
                    "name": "set_source",
                    "arguments": '{"type":"csv"}',
                },
            }
        ]
        msg = await service.add_message(
            session.id,
            "assistant",
            "Setting source",
            tool_calls=tool_calls_data,
            writer_principal="compose_loop",
        )
        assert msg.tool_calls is not None

    @pytest.mark.asyncio
    async def test_add_message_updates_session_updated_at(self, service) -> None:
        session = await service.create_session("alice", "Chat", "local")
        original_updated = session.updated_at.replace(tzinfo=None)
        await service.add_message(session.id, "user", "hello", writer_principal="route_user_message")
        refreshed = await service.get_session(session.id)
        # SQLite strips timezone info; compare naive datetimes (both are UTC)
        refreshed_updated = refreshed.updated_at.replace(tzinfo=None)
        assert refreshed_updated >= original_updated


class TestCompositionStateVersioning:
    """Tests for immutable state snapshots with monotonic versioning."""

    @pytest.mark.asyncio
    async def test_first_state_version_is_1(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state_data = CompositionStateData(is_valid=False)
        state = await service.save_composition_state(session.id, state_data, provenance="session_seed")
        assert isinstance(state, CompositionStateRecord)
        assert state.version == 1
        # New states (not reverts) have no lineage (D2/D7)
        assert state.derived_from_state_id is None

    @pytest.mark.asyncio
    async def test_version_increments_monotonically(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        s1 = await service.save_composition_state(session.id, CompositionStateData(is_valid=False), provenance="session_seed")
        s2 = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        assert s1.version == 1
        assert s2.version == 2

    @pytest.mark.asyncio
    async def test_get_current_state_returns_highest_version(
        self,
        service,
    ) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        await service.save_composition_state(
            session.id,
            CompositionStateData(
                source={**_CURRENT_SOURCE, "options": {"path": "old.csv"}},
                metadata_={"name": "Pipeline", "description": ""},
                is_valid=False,
            ),
            provenance="session_seed",
        )
        await service.save_composition_state(
            session.id,
            CompositionStateData(
                source={**_CURRENT_SOURCE, "options": {"path": "new.csv"}},
                metadata_={"name": "Pipeline", "description": ""},
                is_valid=True,
            ),
            provenance="session_seed",
        )
        current = await service.get_current_state(session.id)
        assert current is not None
        assert current.version == 2
        assert current.is_valid is True

    @pytest.mark.asyncio
    async def test_named_sources_round_trip_through_session_state(self, service) -> None:
        session = await service.create_session("alice", "Multi-source", "local")
        sources = {
            "orders": {
                "plugin": "csv",
                "on_success": "orders_out",
                "options": {"path": "orders.csv", "schema": {"mode": "observed"}},
                "on_validation_failure": "quarantine",
            },
            "refunds": {
                "plugin": "csv",
                "on_success": "refunds_out",
                "options": {"path": "refunds.csv", "schema": {"mode": "observed"}},
                "on_validation_failure": "quarantine",
            },
        }

        await service.save_composition_state(
            session.id,
            CompositionStateData(
                sources=sources,
                outputs=[
                    {"name": "orders_out", "plugin": "json", "options": {"path": "orders.jsonl"}, "on_write_failure": "discard"},
                    {"name": "refunds_out", "plugin": "json", "options": {"path": "refunds.jsonl"}, "on_write_failure": "discard"},
                ],
                metadata_={"name": "Multi-source", "description": ""},
                is_valid=True,
            ),
            provenance="session_seed",
        )

        current = await service.get_current_state(session.id)

        assert current is not None
        assert current.sources == sources

    @pytest.mark.asyncio
    async def test_get_current_state_returns_none_when_empty(
        self,
        service,
    ) -> None:
        session = await service.create_session("alice", "Empty", "local")
        current = await service.get_current_state(session.id)
        assert current is None

    @pytest.mark.asyncio
    async def test_composer_meta_roundtrips_through_persistence(
        self,
        service,
    ) -> None:
        """``composer_meta`` survives DB roundtrip and reaches state record.

        Regression for the ``state.composer_meta.repair_turns_used`` surface
        — the convergence-suite eval scorer reads this field via
        ``GET /api/sessions/{id}/state``. If the DB column is dropped or the
        envelope wrap/unwrap is misaligned, scoring silently ambers.
        """
        session = await service.create_session("alice", "Pipeline", "local")
        state_data = CompositionStateData(
            is_valid=True,
            metadata_={"name": "Pipeline", "description": ""},
            composer_meta={"repair_turns_used": 1},
        )
        saved = await service.save_composition_state(session.id, state_data, provenance="session_seed")
        assert saved.composer_meta is not None
        assert saved.composer_meta["repair_turns_used"] == 1

        # Load via a different code path (get_current_state hits
        # _row_to_state_record / _unwrap_envelope) to prove the value survives
        # the JSON envelope wrap and unwrap.
        loaded = await service.get_current_state(session.id)
        assert loaded is not None
        assert loaded.composer_meta is not None
        assert loaded.composer_meta["repair_turns_used"] == 1

    @pytest.mark.asyncio
    async def test_composer_meta_absent_persists_as_none(
        self,
        service,
    ) -> None:
        """``composer_meta`` defaulting to ``None`` round-trips as ``None``.

        Honest absence: revert/fork paths
        must not synthesise a fake ``repair_turns_used: 0``. The eval scorer
        relies on this distinction (absent => AMBER with explanation, not
        silent pass).
        """
        session = await service.create_session("alice", "Pipeline", "local")
        state_data = CompositionStateData(is_valid=True, metadata_={"name": "Pipeline", "description": ""})
        saved = await service.save_composition_state(session.id, state_data, provenance="session_seed")
        assert saved.composer_meta is None

        loaded = await service.get_current_state(session.id)
        assert loaded is not None
        assert loaded.composer_meta is None

    @pytest.mark.asyncio
    async def test_get_state_versions_returns_all_ascending(
        self,
        service,
    ) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        await service.save_composition_state(session.id, CompositionStateData(is_valid=False), provenance="session_seed")
        await service.save_composition_state(session.id, CompositionStateData(is_valid=False), provenance="session_seed")
        await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        versions = await service.get_state_versions(session.id)
        assert len(versions) == 3
        assert [v.version for v in versions] == [1, 2, 3]

    @pytest.mark.asyncio
    async def test_state_preserves_pipeline_data(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state_data = CompositionStateData(
            source={"type": "csv", "path": "/data/input.csv"},
            nodes=[{"name": "classify", "type": "transform"}],
            edges=[{"from": "source", "to": "classify"}],
            outputs=[{"name": "results", "type": "csv_sink"}],
            metadata_={"pipeline_name": "Test Pipeline"},
            is_valid=True,
            validation_errors=None,
        )
        state = await service.save_composition_state(session.id, state_data, provenance="session_seed")
        assert state.is_valid is True


@pytest.mark.asyncio
@pytest.mark.parametrize("errors", [None, (), (CompositionValidationError(message="detail", error_code="known", component="node"),)])
async def test_structured_validation_errors_persist_exactly(service, engine, errors):
    session = await service.create_session("alice", "Pipeline", "local")
    data = CompositionStateData(validation_errors=errors, metadata_={"name": "Pipeline", "description": ""})
    saved = await service.save_composition_state(session.id, data, provenance="session_seed")
    loaded = await service.get_current_state(session.id)
    assert loaded is not None
    assert loaded.validation_errors == errors
    with engine.connect() as conn:
        raw = conn.execute(
            select(composition_states_table.c.validation_errors).where(composition_states_table.c.id == str(saved.id))
        ).scalar_one()
    expected = (
        None
        if errors is None
        else [{"message": error.message, "error_code": error.error_code, "component": error.component} for error in errors]
    )
    assert raw == expected


@pytest.mark.asyncio
async def test_current_epoch_state_rejects_legacy_string_errors(service, engine):
    session = await service.create_session("alice", "Pipeline", "local")
    saved = await service.save_composition_state(session.id, CompositionStateData(), provenance="session_seed")
    with engine.begin() as conn:
        conn.execute(
            composition_states_table.update().where(composition_states_table.c.id == str(saved.id)).values(validation_errors=["legacy"])
        )
    with pytest.raises(AuditIntegrityError):
        await service.get_current_state(session.id)


_CURRENT_SOURCE = {"plugin": "csv", "on_success": "rows", "on_validation_failure": "discard", "options": {}}


@pytest.mark.asyncio
@pytest.mark.parametrize("has_source", [False, True], ids=["empty-draft", "authored-singular-input"])
async def test_current_state_writer_uses_only_plural_source_payload(service, engine, has_source):
    session = await service.create_session("alice", "Pipeline", "local")
    saved = await service.save_composition_state(
        session.id,
        CompositionStateData(source=_CURRENT_SOURCE if has_source else None, metadata_={"name": "Pipeline", "description": ""}),
        provenance="session_seed",
    )
    table = composition_states_table
    with engine.connect() as conn:
        columns = conn.execute(select(table.c.source, table.c.sources).where(table.c.id == str(saved.id))).one()
        recovery = read_editable_checkpoint(conn, session.id, saved.id)
    expected_sources = {"source": _CURRENT_SOURCE} if has_source else {}
    assert columns.source is None
    assert columns.sources == ({"_version": 1, "data": expected_sources} if has_source else None)
    assert state_from_record(saved).to_dict()["sources"] == expected_sources
    assert recovery.to_dict() == state_from_record(saved).to_dict()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_column", "has_plural"),
    [
        pytest.param(envelope_state_column(_CURRENT_SOURCE), False, id="singular-only"),
        pytest.param(envelope_state_column(_CURRENT_SOURCE), True, id="both-columns"),
        pytest.param({"_version": 1, "data": None}, True, id="wrapped-null"),
        pytest.param({}, True, id="raw-empty-object"),
    ],
)
async def test_checkpoint_readers_refuse_non_null_singular_storage(service, engine, source_column, has_plural):
    session = await service.create_session("alice", "Pipeline", "local")
    saved = await service.save_composition_state(
        session.id,
        CompositionStateData(
            sources={"primary": _CURRENT_SOURCE} if has_plural else None,
            metadata_={"name": "Pipeline", "description": ""},
        ),
        provenance="session_seed",
    )
    table = composition_states_table
    with engine.begin() as conn:
        conn.execute(update(table).where(table.c.id == str(saved.id)).values(source=source_column))

    match = "Saved composition state has a populated singular source column"
    with pytest.raises(AuditIntegrityError, match=match):
        await service.get_state(saved.id)
    graph = await service.read_current_composition_graph(session.id)
    assert graph.record is None
    assert graph.hydration_error == "AuditIntegrityError"
    assert graph.head.state_id == saved.id
    assert graph.head.version == saved.version

    with engine.connect() as conn:
        with pytest.raises(AuditIntegrityError, match=match):
            read_editable_checkpoint(conn, session.id, saved.id)
        (columns,) = conn.execute(
            select(table.c.id, table.c.version, table.c.source, table.c.sources).where(table.c.session_id == str(session.id))
        ).all()
    assert columns.id == str(saved.id)
    assert columns.version == saved.version
    assert columns.source == source_column
    assert columns.sources == envelope_state_column(deep_thaw(saved.sources))


class TestOneActiveRunEnforcement:
    """Tests for B6 -- one active run per session."""

    @pytest.mark.asyncio
    async def test_second_pending_run_raises(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        # First run should succeed
        await service.create_run(session.id, state.id)
        # Second run should fail
        with pytest.raises(RunAlreadyActiveError):
            await service.create_run(session.id, state.id)

    @pytest.mark.asyncio
    async def test_create_run_returns_run_record(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        assert isinstance(run, RunRecord)
        assert run.status == "pending"
        assert run.session_id == session.id
        assert run.state_id == state.id
        assert run.pipeline_yaml is None

    @pytest.mark.asyncio
    async def test_create_run_with_pipeline_yaml(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(
            session.id,
            state.id,
            pipeline_yaml="source:\n  type: csv",
        )
        assert run.pipeline_yaml == "source:\n  type: csv"

    @pytest.mark.asyncio
    async def test_completed_run_allows_new_run(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        # Transition through legal path: pending -> running -> completed
        await service.update_run_status(run.id, "running")
        await service.update_run_status(run.id, "completed", landscape_run_id="lscp-complete-1")
        # New run should succeed
        run2 = await service.create_run(session.id, state.id)
        assert run2.status == "pending"

    @pytest.mark.asyncio
    async def test_failed_run_allows_new_run(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        # Transition through legal path: pending -> running -> failed
        await service.update_run_status(run.id, "running")
        await service.update_run_status(run.id, "failed", error="boom")
        run2 = await service.create_run(session.id, state.id)
        assert run2.status == "pending"

    @pytest.mark.asyncio
    async def test_running_run_blocks_new_run(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(run.id, "running")
        with pytest.raises(RunAlreadyActiveError):
            await service.create_run(session.id, state.id)


class TestGetState:
    """Tests for get_state -- fetch a specific CompositionStateRecord by UUID."""

    @pytest.mark.asyncio
    async def test_get_state_by_id(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        saved = await service.save_composition_state(
            session.id,
            CompositionStateData(
                source=_CURRENT_SOURCE,
                metadata_={"name": "Pipeline", "description": ""},
                is_valid=True,
            ),
            provenance="session_seed",
        )
        fetched = await service.get_state(saved.id)
        assert fetched.id == saved.id
        assert fetched.version == saved.version

    @pytest.mark.asyncio
    async def test_get_state_not_found_raises(self, service) -> None:
        with pytest.raises(CompositionStateNotFoundError, match="not found"):
            await service.get_state(uuid.uuid4())


class TestGetStateInSession:
    """Tests for get_state_in_session -- scoped read with Tier 1 invariant check.

    The requested session must own the stored graph.
    """

    @pytest.mark.asyncio
    async def test_returns_record_when_session_matches(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        saved = await service.save_composition_state(
            session.id,
            CompositionStateData(source=_CURRENT_SOURCE, is_valid=True, metadata_={"name": "Pipeline", "description": ""}),
            provenance="session_seed",
        )
        fetched = await service.get_state_in_session(saved.id, session.id)
        assert fetched.id == saved.id
        assert fetched.session_id == session.id

    @pytest.mark.asyncio
    async def test_raises_audit_integrity_error_on_session_mismatch(self, service) -> None:
        """State belongs to session A, caller says it's in session B — Tier 1."""
        from elspeth.contracts.errors import AuditIntegrityError

        session_a = await service.create_session("alice", "Pipeline A", "local")
        session_b = await service.create_session("alice", "Pipeline B", "local")
        state_in_a = await service.save_composition_state(
            session_a.id,
            CompositionStateData(source=_CURRENT_SOURCE, is_valid=True, metadata_={"name": "Pipeline A", "description": ""}),
            provenance="session_seed",
        )
        with pytest.raises(AuditIntegrityError, match="Tier 1 audit anomaly"):
            await service.get_state_in_session(state_in_a.id, session_b.id)

    @pytest.mark.asyncio
    async def test_raises_named_error_when_state_missing(self, service) -> None:
        """Nonexistent state_id raises its owned absence type.

        Absence is distinguishable from corruption — callers that map to
        404 rely on the exception class to know which is which.
        """
        session = await service.create_session("alice", "Pipeline", "local")
        with pytest.raises(CompositionStateNotFoundError, match="not found"):
            await service.get_state_in_session(uuid.uuid4(), session.id)


class TestGetRun:
    """Tests for get_run -- fetch a RunRecord by UUID."""

    @pytest.mark.asyncio
    async def test_get_run_returns_record(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        created = await service.create_run(session.id, state.id)
        fetched = await service.get_run(created.id)
        assert isinstance(fetched, RunRecord)
        assert await service.find_run(created.id) == fetched
        assert fetched.id == created.id
        assert fetched.status == "pending"

    @pytest.mark.asyncio
    async def test_get_run_not_found_raises(self, service) -> None:
        run_id = uuid.uuid4()
        assert await service.find_run(run_id) is None
        with pytest.raises(RunNotFoundError, match="not found"):
            await service.get_run(run_id)


class TestGetActiveRun:
    """Tests for get_active_run -- pending/running run for a session."""

    @pytest.mark.asyncio
    async def test_returns_active_run(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        active = await service.get_active_run(session.id)
        assert active is not None
        assert active.id == run.id

    @pytest.mark.asyncio
    async def test_returns_none_when_no_active_run(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        active = await service.get_active_run(session.id)
        assert active is None

    @pytest.mark.asyncio
    async def test_returns_none_after_completion(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(run.id, "running")
        await service.update_run_status(run.id, "completed", landscape_run_id="lscp-active-none")
        active = await service.get_active_run(session.id)
        assert active is None


class TestUpdateRunStatusExpanded:
    """Tests for expanded update_run_status signature (R6)."""

    @pytest.mark.asyncio
    async def test_update_with_error(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(run.id, "running")
        await service.update_run_status(
            run.id,
            "failed",
            error="Source file not found",
        )
        fetched = await service.get_run(run.id)
        assert fetched.status == "failed"
        assert fetched.error == "Source file not found"
        assert fetched.finished_at is not None

    @pytest.mark.asyncio
    async def test_update_with_landscape_run_id(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(run.id, "running")
        await service.update_run_status(
            run.id,
            "completed_with_failures",
            landscape_run_id="lscp-abc-123",
            rows_processed=100,
            rows_succeeded=4,
            rows_routed_success=4,
            rows_routed_failure=0,
            rows_failed=3,
        )
        fetched = await service.get_run(run.id)
        assert fetched.status == "completed_with_failures"
        assert fetched.landscape_run_id == "lscp-abc-123"
        assert fetched.rows_processed == 100
        assert fetched.rows_succeeded == 4
        assert fetched.rows_routed_success == 4
        assert fetched.rows_routed_failure == 0
        assert fetched.rows_failed == 3


class TestAdr019LegacyCounterReadCompatibility:
    """Pre-ADR-019 sessions.db rows used disjoint routed/quarantine counters."""

    @staticmethod
    def _accounting_from_run(run: RunRecord) -> RunAccounting:
        return RunAccounting(
            source=RunAccountingSource(rows_processed=run.rows_processed, rows_rejected=0, rows_read=run.rows_processed),
            tokens=RunAccountingTokens(
                emitted=run.rows_succeeded + run.rows_failed,
                terminal=run.rows_succeeded + run.rows_failed,
                succeeded=run.rows_succeeded,
                failed=run.rows_failed,
                structural=0,
                pending=0,
                abandoned=0,
            ),
            routing=RunAccountingRouting(
                routed_success=run.rows_routed_success,
                routed_failure=run.rows_routed_failure,
                quarantined=run.rows_quarantined,
                discarded=0,
            ),
            integrity=RunAccountingIntegrity(
                closure="closed",
                missing_terminal_outcomes=0,
                duplicate_terminal_outcomes=0,
            ),
        )

    @staticmethod
    def _status_response_from_run(run: RunRecord) -> RunStatusResponse:
        return RunStatusResponse(
            run_id=str(run.id),
            status=run.status,
            started_at=run.started_at,
            finished_at=run.finished_at,
            accounting=TestAdr019LegacyCounterReadCompatibility._accounting_from_run(run),
            error=run.error,
            landscape_run_id=run.landscape_run_id,
        )

    @pytest.mark.asyncio
    async def test_get_run_normalizes_legacy_gate_routed_success_counter(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(run.id, "running")
        await service.update_run_status(
            run.id,
            "completed",
            landscape_run_id="lscp-legacy-gate",
            rows_processed=4,
            rows_succeeded=0,
            rows_failed=0,
            rows_routed_success=4,
            rows_routed_failure=0,
            rows_quarantined=0,
        )

        fetched = await service.get_run(run.id)

        assert fetched.rows_succeeded == 4
        assert fetched.rows_routed_success == 4
        response = self._status_response_from_run(fetched)
        assert response.status == "completed"

    @pytest.mark.asyncio
    async def test_get_run_normalizes_legacy_quarantine_failure_counter(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(run.id, "running")
        await service.update_run_status(
            run.id,
            "completed_with_failures",
            landscape_run_id="lscp-legacy-quarantine",
            rows_processed=3,
            rows_succeeded=1,
            rows_failed=0,
            rows_routed_success=0,
            rows_routed_failure=0,
            rows_quarantined=2,
        )

        fetched = await service.get_run(run.id)

        assert fetched.rows_failed == 2
        assert fetched.rows_quarantined == 2
        response = self._status_response_from_run(fetched)
        assert response.status == "completed_with_failures"

    @pytest.mark.asyncio
    async def test_get_run_leaves_current_subset_counters_unchanged(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(run.id, "running")
        await service.update_run_status(
            run.id,
            "completed",
            landscape_run_id="lscp-current-gate",
            rows_processed=4,
            rows_succeeded=4,
            rows_failed=0,
            rows_routed_success=2,
            rows_routed_failure=0,
            rows_quarantined=0,
        )

        fetched = await service.get_run(run.id)

        assert fetched.rows_succeeded == 4
        assert fetched.rows_routed_success == 2

    @pytest.mark.asyncio
    async def test_update_not_found_raises(self, service) -> None:
        with pytest.raises(RunNotFoundError, match="not found"):
            await service.update_run_status(uuid.uuid4(), "completed")

    @pytest.mark.asyncio
    async def test_update_with_explicit_custody_reports_missing_run(self, service: FencedSessionServiceHarness) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        async with service._call_context(session.id, SessionOperationKind.EXECUTE) as context:
            with pytest.raises(RunNotFoundError, match="Run not found"):
                await service.update_run_status(uuid.uuid4(), "completed", session_operation_context=context)

    @pytest.mark.asyncio
    async def test_completed_requires_landscape_run_id(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(run.id, "running")
        with pytest.raises(ValueError, match="landscape_run_id"):
            await service.update_run_status(run.id, "completed")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["completed", "completed_with_failures", "empty"])
    async def test_operator_completion_status_requires_landscape_run_id(self, service, status) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(run.id, "running")
        with pytest.raises(ValueError, match="landscape_run_id"):
            await service.update_run_status(run.id, status)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["completed_with_failures", "empty"])
    async def test_widened_operator_completion_status_stamps_finished_at(self, service, status) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(run.id, "running")
        await service.update_run_status(run.id, status, landscape_run_id=f"lscp-{status}")

        fetched = await service.get_run(run.id)
        assert fetched.status == status
        assert fetched.finished_at is not None
        assert fetched.landscape_run_id == f"lscp-{status}"

    @pytest.mark.asyncio
    async def test_failed_requires_error(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(run.id, "running")
        with pytest.raises(ValueError, match="requires error"):
            await service.update_run_status(run.id, "failed")


class TestRunTransitionEnforcement:
    """Tests for D3 -- LEGAL_RUN_TRANSITIONS enforcement."""

    @pytest.mark.asyncio
    async def test_legal_transition_pending_to_running(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(run.id, "running")
        fetched = await service.get_run(run.id)
        assert fetched.status == "running"

    @pytest.mark.asyncio
    async def test_legal_transition_pending_to_cancelled(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(run.id, "cancelled")
        fetched = await service.get_run(run.id)
        assert fetched.status == "cancelled"
        assert fetched.finished_at is not None

    @pytest.mark.asyncio
    async def test_illegal_transition_pending_to_completed_raises(
        self,
        service,
    ) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        with pytest.raises(IllegalRunTransitionError, match=r"Illegal.*transition"):
            await service.update_run_status(run.id, "completed", landscape_run_id="lscp-illegal")

    @pytest.mark.asyncio
    async def test_illegal_transition_completed_to_running_raises(
        self,
        service,
    ) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(run.id, "running")
        await service.update_run_status(run.id, "completed", landscape_run_id="lscp-finished")
        with pytest.raises(IllegalRunTransitionError, match=r"Illegal.*transition"):
            await service.update_run_status(run.id, "running")


class TestLandscapeRunIdWriteOnce:
    """Tests for D4 -- landscape_run_id is write-once."""

    @pytest.mark.asyncio
    async def test_set_landscape_run_id(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(
            run.id,
            "running",
            landscape_run_id="lscp-001",
        )
        fetched = await service.get_run(run.id)
        assert fetched.landscape_run_id == "lscp-001"

    @pytest.mark.asyncio
    async def test_overwrite_landscape_run_id_raises(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(
            run.id,
            "running",
            landscape_run_id="lscp-001",
        )
        with pytest.raises(ValueError, match=r"landscape_run_id.*already set"):
            await service.update_run_status(
                run.id,
                "completed",
                landscape_run_id="lscp-002",
            )

    @pytest.mark.asyncio
    async def test_none_landscape_run_id_does_not_overwrite(
        self,
        service,
    ) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(
            run.id,
            "running",
            landscape_run_id="lscp-001",
        )
        # Passing None (default) should not trigger the write-once guard
        await service.update_run_status(run.id, "completed")
        fetched = await service.get_run(run.id)
        assert fetched.landscape_run_id == "lscp-001"


class TestCancelOrphanedRuns:
    """Tests for D5 -- cancel_orphaned_runs."""


class TestCancelAllOrphanedRuns:
    """Tests for cancel_all_orphaned_runs (global startup cleanup)."""

    @pytest.mark.asyncio
    async def test_cancels_all_non_terminal_runs_without_age_filter(self, service) -> None:
        """Default (max_age_seconds=None) cancels ALL pending/running runs,
        not just old ones. Critical for single-process server restarts."""
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        # Create a fresh run (just created, zero age)
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(run.id, "running")

        # No age filter — should cancel even a brand-new run
        cancelled = await service.cancel_all_orphaned_runs()
        assert cancelled == 1

        updated = await service.get_run(run.id)
        assert updated.status == "cancelled"

    @pytest.mark.asyncio
    async def test_record_returning_cleanup_preserves_landscape_run_id(self, service) -> None:
        """Startup reconciliation needs cancelled run records to update Landscape."""
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(run.id, "running", landscape_run_id="lscp-orphan-1")

        cancelled = await service.cancel_all_orphaned_run_records(
            reason="Orphaned by server restart - no active process",
        )

        assert len(cancelled) == 1
        cancelled_run = cancelled[0]
        assert cancelled_run.id == run.id
        assert cancelled_run.status == "cancelled"
        assert cancelled_run.finished_at is not None
        assert cancelled_run.error == "Orphaned by server restart - no active process"
        assert cancelled_run.landscape_run_id == "lscp-orphan-1"

    @pytest.mark.asyncio
    async def test_cancels_pending_runs_without_age_filter(self, service) -> None:
        """Pending runs (never transitioned to running) are also cancelled."""
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        await service.create_run(session.id, state.id)

        cancelled = await service.cancel_all_orphaned_runs()
        assert cancelled == 1

    @pytest.mark.asyncio
    async def test_does_not_cancel_terminal_runs(self, service) -> None:
        """Completed/cancelled/failed runs are never touched."""
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(run.id, "running")
        await service.update_run_status(run.id, "completed", landscape_run_id="lscp-global-1")

        cancelled = await service.cancel_all_orphaned_runs()
        assert cancelled == 0

    @pytest.mark.asyncio
    async def test_age_filter_still_works_when_provided(self, service) -> None:
        """When max_age_seconds is given, only old runs are cancelled."""
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(run.id, "running")

        # Run was just created — 3600s filter should skip it
        cancelled = await service.cancel_all_orphaned_runs(max_age_seconds=3600)
        assert cancelled == 0

    @pytest.mark.asyncio
    async def test_unblocks_session_after_cancellation(self, service) -> None:
        """After cancelling orphaned runs, session can accept new runs."""
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        await service.create_run(session.id, state.id)

        await service.cancel_all_orphaned_runs()

        # Session should now be unblocked
        run2 = await service.create_run(session.id, state.id)
        assert run2.status == "pending"


class TestLandscapeReconciliationMarkers:
    @staticmethod
    async def _cancelled_run(service, *, reason: str, landscape_run_id: str | None) -> RunRecord:
        owner_id = str(uuid.uuid4())
        with service._engine.begin() as conn:
            ensure_test_identity(conn, identity_id=owner_id)
        session = await service.create_session(owner_id, "Pipeline", "local")
        state = await service.save_composition_state(
            session.id,
            CompositionStateData(is_valid=True),
            provenance="session_seed",
        )
        run = await service.create_run(session.id, state.id)
        if landscape_run_id is not None:
            await service.update_run_status(run.id, "running", landscape_run_id=landscape_run_id)
        cancelled = await service.cancel_all_orphaned_run_records(reason=reason)
        assert len(cancelled) == 1
        return cancelled[0]

    @pytest.mark.asyncio
    async def test_exact_pending_suffix_selection_includes_null_anchor_and_excludes_other_errors(self, service) -> None:
        pending_null = await self._cancelled_run(
            service,
            reason=f"startup reason {LANDSCAPE_RECONCILIATION_PENDING_SUFFIX}",
            landscape_run_id=None,
        )
        pending_anchor = await self._cancelled_run(
            service,
            reason=f"periodic reason {LANDSCAPE_RECONCILIATION_PENDING_SUFFIX}",
            landscape_run_id="landscape-1",
        )
        await self._cancelled_run(service, reason="ordinary user error", landscape_run_id="landscape-2")
        await self._cancelled_run(
            service,
            reason=f"embedded {LANDSCAPE_RECONCILIATION_PENDING_SUFFIX} trailing text",
            landscape_run_id="landscape-3",
        )
        await self._cancelled_run(
            service,
            reason=f"startup reason {LANDSCAPE_RECONCILIATION_COMPLETE_SUFFIX}",
            landscape_run_id="landscape-4",
        )
        await self._cancelled_run(
            service,
            reason=f"startup reason {LANDSCAPE_RECONCILIATION_ABSENT_SUFFIX}",
            landscape_run_id="landscape-5",
        )

        candidates = await service.list_pending_landscape_reconciliations()

        assert {candidate.id for candidate in candidates} == {pending_null.id, pending_anchor.id}
        assert {candidate.landscape_run_id for candidate in candidates} == {None, "landscape-1"}

    @pytest.mark.asyncio
    async def test_outcome_update_is_atomic_exact_and_preserves_reason(self, service) -> None:
        complete = await self._cancelled_run(
            service,
            reason=f"human readable startup reason {LANDSCAPE_RECONCILIATION_PENDING_SUFFIX}",
            landscape_run_id=None,
        )
        absent = await self._cancelled_run(
            service,
            reason=f"human readable periodic reason {LANDSCAPE_RECONCILIATION_PENDING_SUFFIX}",
            landscape_run_id="missing-landscape",
        )

        await service.mark_landscape_reconciliation_outcomes(
            complete_run_ids=frozenset({complete.id}),
            absent_run_ids=frozenset({absent.id}),
        )

        complete_row = await service.get_run(complete.id)
        absent_row = await service.get_run(absent.id)
        assert complete_row.error == f"human readable startup reason {LANDSCAPE_RECONCILIATION_COMPLETE_SUFFIX}"
        assert absent_row.error == f"human readable periodic reason {LANDSCAPE_RECONCILIATION_ABSENT_SUFFIX}"
        assert await service.list_pending_landscape_reconciliations() == []

    @pytest.mark.asyncio
    async def test_outcome_update_rejects_overlap_without_mutation(self, service) -> None:
        candidate = await self._cancelled_run(
            service,
            reason=f"startup reason {LANDSCAPE_RECONCILIATION_PENDING_SUFFIX}",
            landscape_run_id="landscape-1",
        )
        with pytest.raises(ValueError, match="overlap"):
            await service.mark_landscape_reconciliation_outcomes(
                complete_run_ids=frozenset({candidate.id}),
                absent_run_ids=frozenset({candidate.id}),
            )
        assert [row.id for row in await service.list_pending_landscape_reconciliations()] == [candidate.id]


class TestCancelAllOrphanedRunsExcludeRunIds:
    """Tests for exclude_run_ids — liveness-aware orphan cleanup."""

    @pytest.mark.asyncio
    async def test_excludes_live_run_ids_from_cancellation(self, service) -> None:
        """Runs with IDs in exclude_run_ids are skipped even if they exceed max_age."""
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(run.id, "running")

        # Exclude this run's ID — it should NOT be cancelled
        cancelled = await service.cancel_all_orphaned_runs(
            max_age_seconds=0,
            exclude_run_ids=frozenset({str(run.id)}),
        )
        assert cancelled == 0

        # Run should still be running
        fetched = await service.get_run(run.id)
        assert fetched.status == "running"

    @pytest.mark.asyncio
    async def test_cancels_non_excluded_runs(self, service) -> None:
        """Runs NOT in exclude_run_ids are still cancelled normally."""
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(run.id, "running")

        # Exclude a different run ID — this run should be cancelled
        cancelled = await service.cancel_all_orphaned_runs(
            max_age_seconds=0,
            exclude_run_ids=frozenset({"not-this-run-id"}),
        )
        assert cancelled == 1

        fetched = await service.get_run(run.id)
        assert fetched.status == "cancelled"

    @pytest.mark.asyncio
    async def test_empty_exclude_set_cancels_all(self, service) -> None:
        """Empty exclude_run_ids (default) does not change behaviour."""
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(run.id, "running")

        cancelled = await service.cancel_all_orphaned_runs(
            max_age_seconds=0,
            exclude_run_ids=frozenset(),
        )
        assert cancelled == 1


class TestCancelAllOrphanedRunsReason:
    """Tests for reason parameter — error provenance on orphan cancellation."""

    @pytest.mark.asyncio
    async def test_reason_written_to_error_column(self, service) -> None:
        """When reason is provided, it's stored in the run's error field."""
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(run.id, "running")

        await service.cancel_all_orphaned_runs(
            max_age_seconds=0,
            reason="Orphaned by server restart — no active process",
        )

        fetched = await service.get_run(run.id)
        assert fetched.status == "cancelled"
        assert fetched.error == "Orphaned by server restart — no active process"

    @pytest.mark.asyncio
    async def test_no_reason_leaves_error_null(self, service) -> None:
        """When reason is None (default), error field stays unset."""
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(run.id, "running")

        await service.cancel_all_orphaned_runs(max_age_seconds=0)

        fetched = await service.get_run(run.id)
        assert fetched.status == "cancelled"
        assert fetched.error is None


class TestCancelledTerminalTransitions:
    """Tests for cancelled as a terminal state — no outgoing transitions.

    These transitions are the exact paths triggered when the orphan cleanup
    cancels a run in the DB while the executor thread is still running.
    The executor then tries cancelled→completed or cancelled→failed,
    both of which must be rejected.
    """

    @pytest.mark.asyncio
    async def test_illegal_transition_cancelled_to_completed_raises(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(run.id, "cancelled")
        with pytest.raises(IllegalRunTransitionError, match=r"Illegal.*transition"):
            await service.update_run_status(run.id, "completed", landscape_run_id="lscp-cancelled")

    @pytest.mark.asyncio
    async def test_illegal_transition_cancelled_to_failed_raises(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        await service.update_run_status(run.id, "cancelled")
        with pytest.raises(IllegalRunTransitionError, match=r"Illegal.*transition"):
            await service.update_run_status(run.id, "failed", error="boom")


class TestArchiveSessionWithActiveRun:
    """Tests for archive_session when a run is active."""

    @pytest.mark.asyncio
    async def test_archive_soft_hides_session_with_active_run(self, service) -> None:
        """A session with a durable run is soft-archived, not deleted.

        Commit 4c3e81182 ("Polish RC5 composer UX and archive behavior")
        defined the contract: ``archive_session`` physically deletes
        sessions with no durable history (no runs, no composer
        completion events) and soft-hides sessions that have either.
        An active run counts as durable history — the row remains, an
        ``archived_at`` timestamp is set, and the session is hidden
        from the default list but visible when ``include_archived``
        is requested. Preserving the row keeps the run's audit
        lineage queryable.
        """
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        await service.create_run(session.id, state.id)

        await service.archive_session(session.id)

        archived = await service.get_session(session.id)
        assert archived.archived_at is not None, "Soft-archive should populate archived_at, not delete the row"

        default_listing = await service.list_sessions("alice", "local")
        assert session.id not in [s.id for s in default_listing], "Soft-archived session must be hidden from default listing"

        with_archived = await service.list_sessions("alice", "local", include_archived=True)
        assert session.id in [s.id for s in with_archived], "Soft-archived session must be retrievable via include_archived"


class _FrozenClock:
    """Stand in for the ``datetime`` module with a caller-controlled ``now``."""

    def __init__(self, clock: dict[str, datetime]) -> None:
        self._clock = clock

    def now(self, tz=None):
        del tz
        return self._clock["now"]


class TestRunDiagnosticsAuditMessage:
    """add_run_diagnostics_audit_message proves authority durably (elspeth-0fcf68d50f)."""

    async def _session_state_run(self, service):
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        return session, state, run

    @pytest.mark.asyncio
    async def test_run_diagnostics_insert_has_no_private_call_custody(self, service, engine, monkeypatch) -> None:
        from elspeth.web.composer.diagnostic_evidence import build_private_tool_evidence
        from elspeth.web.sessions.routes.messages import _project_listing

        session, state, run = await self._session_state_run(service)
        authority = RunDiagnosticsAuditAuthority(run_id=run.id, session_id=session.id, state_id=state.id)
        usage = [(7, 3), (12, 8)]
        with engine.begin() as conn:
            grant_test_pipeline_user(conn, identity_id=session.user_id)
        async with acquire_compose_context(service, session.id) as context:
            attempts = [await service.begin_provider_attempt(session_operation_context=context, source="composer") for _ in usage]
            evidence = build_private_tool_evidence(
                session_id=str(session.id),
                operation_id=context.fence.operation_id,
                operation_epoch=context.fence.operation_epoch,
                tool_call_id="private-diagnostics",
                tool_name="create_blob",
                status="success",
                arguments_canonical="{}",
                result_canonical='{"success":true}',
            )
        calls = tuple(
            replace(
                _llm_call_record(started_at=attempt.started_at),
                call_id=attempt.attempt_id,
                prompt_tokens=prompt,
                completion_tokens=completion,
                total_tokens=prompt + completion,
            )
            for attempt, (prompt, completion) in zip(attempts, usage, strict=True)
        )
        await _persist_run_diagnostics_llm_calls(service, authority, calls, plugin_crash_pending=False)
        messages = await service.get_messages(session.id, include_private_evidence=False, for_listing=True)
        audits = [row for row in messages if row.role == "audit"]
        listed, unavailable = _project_listing(audits, audits, state_versions_by_id={}, include_raw_content=False, rejections=None)
        assert unavailable == 0
        assert [row.model_dump(mode="json")["tool_calls"] for row in listed] == [
            [{**llm_call_audit_envelope(call), "run_id": str(run.id)}] for call in calls
        ]
        with engine.connect() as conn:
            validate_transcript_private_custody(conn, str(session.id))
        # Once the attempts are checkpointed, replay keeps the same audit and ledger rows.
        await _persist_run_diagnostics_llm_calls(service, authority, calls, plugin_crash_pending=False)

        append = service.add_run_diagnostics_audit_messages_atomic

        async def add_private_envelope(run_authority, drafts):
            (draft,) = drafts
            assert draft.tool_calls is not None
            return await append(run_authority, (replace(draft, tool_calls=(*draft.tool_calls, evidence.to_envelope())),))

        monkeypatch.setattr(service, "add_run_diagnostics_audit_messages_atomic", add_private_envelope)
        with pytest.raises(AuditIntegrityError, match="requires the typed chat writer"):
            await _persist_run_diagnostics_llm_calls(service, authority, (_llm_call_record(),), plugin_crash_pending=False)

        columns = chat_messages_table.c
        ledger = token_usage_ledger_table.c
        with engine.connect() as conn:
            rows = conn.execute(
                select(
                    columns.tool_calls,
                    columns.private_call_operation_id,
                    columns.private_call_operation_epoch,
                    columns.private_call_tool_call_id,
                )
                .where(columns.session_id == str(session.id), columns.writer_principal == "run_diagnostics")
                .order_by(columns.sequence_no)
            ).all()
            charged = conn.execute(
                select(ledger.prompt_tokens, ledger.completion_tokens)
                .where(ledger.session_id == str(session.id), ledger.source == "composer")
                .order_by(ledger.prompt_tokens)
            ).all()
        assert rows == [([{**llm_call_audit_envelope(call), "run_id": str(run.id)}], None, None, None) for call in calls]
        assert charged == usage

    @pytest.mark.asyncio
    async def test_audit_row_is_stamped_under_the_lock_not_at_call_entry(self, service, monkeypatch) -> None:
        """The audit row must be timed by the transaction that writes it.

        An append that waits on the session lock must not carry a timestamp
        from before the transaction it commits in. The clock is advanced
        exactly when the lock is taken, so a pre-lock capture is
        distinguishable from a post-lock one without depending on timing.
        """
        session, state, run = await self._session_state_run(service)
        authority = RunDiagnosticsAuditAuthority(run_id=run.id, session_id=session.id, state_id=state.id)

        before_lock = datetime(2026, 8, 2, 12, 0, 0, tzinfo=UTC)
        after_lock = datetime(2026, 8, 2, 12, 0, 30, tzinfo=UTC)
        clock = {"now": before_lock}
        import elspeth.web.coordination.run_diagnostics_authority as authority_module

        original_lock = authority_module.locked_session_transaction

        @contextlib.contextmanager
        def advance_clock_on_lock(engine, session_id):
            clock["now"] = after_lock
            with original_lock(engine, session_id) as conn:
                yield conn

        monkeypatch.setattr(authority_module, "locked_session_transaction", advance_clock_on_lock)
        monkeypatch.setattr(authority_module, "datetime", _FrozenClock(clock))

        record = await service.add_run_diagnostics_audit_message(authority, "stamped under the lock")

        assert record.created_at == after_lock, "the audit row was stamped before the writing transaction acquired the lock"

    @pytest.mark.asyncio
    async def test_service_delegates_to_handle_free_repository_authority(self, service) -> None:
        """The service must own no inline writer — every append goes through the authority."""
        session, state, run = await self._session_state_run(service)
        authority = RunDiagnosticsAuditAuthority(run_id=run.id, session_id=session.id, state_id=state.id)

        class RefusingAuthority:
            def append_audit_message(self, **_kwargs) -> ChatMessageRecord:
                raise RuntimeError("delegated-to-run-diagnostics-authority")

        service._run_diagnostics_audit_authority = RefusingAuthority()

        with pytest.raises(RuntimeError, match="delegated-to-run-diagnostics-authority"):
            await service.add_run_diagnostics_audit_message(authority, "must delegate")

    @pytest.mark.asyncio
    async def test_success_appends_run_attributed_audit_row(self, service) -> None:
        session, state, run = await self._session_state_run(service)
        authority = RunDiagnosticsAuditAuthority(run_id=run.id, session_id=session.id, state_id=state.id)

        record = await service.add_run_diagnostics_audit_message(
            authority,
            "diagnostics explanation audited",
            tool_calls=[{**_llm_call_envelope(), "run_id": str(run.id)}],
        )

        assert record.role == "audit"
        assert record.writer_principal == "run_diagnostics"
        assert record.composition_state_id == state.id
        messages = await service.get_messages(session.id)
        (stored,) = [m for m in messages if m.id == record.id]
        assert stored.writer_principal == "run_diagnostics"
        assert stored.sequence_no == record.sequence_no
        refreshed = await service.get_session(session.id)
        assert refreshed.updated_at >= session.updated_at

    @pytest.mark.asyncio
    async def test_missing_run_refused_without_consuming_sequence(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        before = await service.add_message(session.id, "user", "hello", writer_principal="route_user_message")
        authority = RunDiagnosticsAuditAuthority(run_id=uuid.uuid4(), session_id=session.id, state_id=state.id)

        with pytest.raises(RunDiagnosticsAuthorityLostError) as exc_info:
            await service.add_run_diagnostics_audit_message(authority, "orphaned")
        assert exc_info.value.reason == "run_missing"

        after = await service.add_message(session.id, "user", "again", writer_principal="route_user_message")
        assert after.sequence_no == before.sequence_no + 1, "refused authority must not consume a chat sequence number"
        contents = [m.content for m in await service.get_messages(session.id)]
        assert "orphaned" not in contents

    @pytest.mark.asyncio
    async def test_state_rebound_refused(self, service) -> None:
        session, _state, run = await self._session_state_run(service)
        other_state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        authority = RunDiagnosticsAuditAuthority(run_id=run.id, session_id=session.id, state_id=other_state.id)

        with pytest.raises(RunDiagnosticsAuthorityLostError) as exc_info:
            await service.add_run_diagnostics_audit_message(authority, "wrong state")
        assert exc_info.value.reason == "run_rebound"

    @pytest.mark.asyncio
    async def test_foreign_session_refused(self, service) -> None:
        _session, state, run = await self._session_state_run(service)
        other_session = await service.create_session("alice", "Other", "local")
        authority = RunDiagnosticsAuditAuthority(run_id=run.id, session_id=other_session.id, state_id=state.id)

        with pytest.raises(RunDiagnosticsAuthorityLostError) as exc_info:
            await service.add_run_diagnostics_audit_message(authority, "wrong session")
        assert exc_info.value.reason == "run_rebound"
        assert await service.get_messages(other_session.id) == []

    @pytest.mark.asyncio
    async def test_archived_session_refused(self, service) -> None:
        session, state, run = await self._session_state_run(service)
        # A session with a durable run is soft-archived, so the row and
        # its archived_at survive for this authority check to see.
        await service.archive_session(session.id)
        authority = RunDiagnosticsAuditAuthority(run_id=run.id, session_id=session.id, state_id=state.id)

        with pytest.raises(RunDiagnosticsAuthorityLostError) as exc_info:
            await service.add_run_diagnostics_audit_message(authority, "after archive")
        assert exc_info.value.reason == "session_archived"

    @pytest.mark.asyncio
    async def test_missing_session_refused(self, service) -> None:
        _session, state, run = await self._session_state_run(service)
        authority = RunDiagnosticsAuditAuthority(run_id=run.id, session_id=uuid.uuid4(), state_id=state.id)

        with pytest.raises(RunDiagnosticsAuthorityLostError) as exc_info:
            await service.add_run_diagnostics_audit_message(authority, "no session")
        assert exc_info.value.reason == "session_missing"


class TestRunDiagnosticsAuditMessagesAtomic:
    """The diagnostics cohort settles all-or-nothing (elspeth-90231248dc)."""

    async def _session_state_run(self, service):
        session = await service.create_session("alice", "Pipeline", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")
        run = await service.create_run(session.id, state.id)
        return session, state, run

    @pytest.mark.asyncio
    async def test_cohort_lands_contiguously_under_one_authority_proof(self, service) -> None:
        session, state, run = await self._session_state_run(service)
        authority = RunDiagnosticsAuditAuthority(run_id=run.id, session_id=session.id, state_id=state.id)
        drafts = tuple(
            RunDiagnosticsAuditDraft(
                content=f"diagnostics call {i}",
                tool_calls=({**_llm_call_envelope(), "run_id": str(run.id)},),
            )
            for i in range(3)
        )

        records = await service.add_run_diagnostics_audit_messages_atomic(authority, drafts)

        assert [r.content for r in records] == ["diagnostics call 0", "diagnostics call 1", "diagnostics call 2"]
        sequence_nos = [r.sequence_no for r in records]
        assert sequence_nos == list(range(sequence_nos[0], sequence_nos[0] + 3)), "cohort rows must occupy one contiguous sequence block"
        assert len({r.created_at for r in records}) == 1, "cohort rows must share one transaction timestamp"
        stored = await service.get_messages(session.id)
        by_id = {m.id: m for m in stored}
        for record in records:
            assert by_id[record.id].writer_principal == "run_diagnostics"
            assert by_id[record.id].composition_state_id == state.id

    @pytest.mark.asyncio
    async def test_mid_cohort_failure_leaves_zero_rows_durable(self, service) -> None:
        """A cohort whose LAST row cannot be written must persist nothing.

        The unserializable envelope on the final draft makes its INSERT
        raise after the earlier rows' INSERTs executed in the same
        transaction — if any prefix survives, the write path is a
        per-row loop again, which is the defect this method removed.
        """
        session, state, run = await self._session_state_run(service)
        authority = RunDiagnosticsAuditAuthority(run_id=run.id, session_id=session.id, state_id=state.id)
        drafts = (
            RunDiagnosticsAuditDraft(content="prefix row 0"),
            RunDiagnosticsAuditDraft(content="prefix row 1"),
            RunDiagnosticsAuditDraft(content="poison row", tool_calls=({"payload": object()},)),
        )

        with pytest.raises(Exception):  # noqa: B017 - dialect-specific serialization error class
            await service.add_run_diagnostics_audit_messages_atomic(authority, drafts)

        contents = [m.content for m in await service.get_messages(session.id)]
        assert "prefix row 0" not in contents, "mid-cohort failure durably committed a prefix"
        assert "prefix row 1" not in contents, "mid-cohort failure durably committed a prefix"

    @pytest.mark.asyncio
    async def test_lost_authority_refuses_whole_cohort(self, service) -> None:
        session, state, run = await self._session_state_run(service)
        await service.archive_session(session.id)
        authority = RunDiagnosticsAuditAuthority(run_id=run.id, session_id=session.id, state_id=state.id)

        with pytest.raises(RunDiagnosticsAuthorityLostError) as exc_info:
            await service.add_run_diagnostics_audit_messages_atomic(
                authority,
                (RunDiagnosticsAuditDraft(content="after archive"),),
            )
        assert exc_info.value.reason == "session_archived"

    @pytest.mark.asyncio
    async def test_empty_cohort_is_a_noop(self, service) -> None:
        session, state, run = await self._session_state_run(service)
        authority = RunDiagnosticsAuditAuthority(run_id=run.id, session_id=session.id, state_id=state.id)
        before = await service.get_session(session.id)

        assert await service.add_run_diagnostics_audit_messages_atomic(authority, ()) == ()

        refreshed = await service.get_session(session.id)
        assert refreshed.updated_at == before.updated_at, "an empty cohort must not bump updated_at"


class TestGetMessagesNonexistentSession:
    """Tests for get_messages behavior with a nonexistent session."""

    @pytest.mark.asyncio
    async def test_get_messages_returns_empty_for_nonexistent_session(self, service) -> None:
        """get_messages silently returns [] for a nonexistent session_id.

        This is by design — the WHERE clause filters by session_id and
        returns no rows. Callers (routes) should verify session existence
        via _verify_session_ownership before calling get_messages.
        """
        import uuid

        result = await service.get_messages(uuid.uuid4())
        assert result == []


class TestPagination:
    """Tests for limit/offset pagination on list endpoints."""

    @pytest.mark.asyncio
    async def test_list_sessions_limit(self, service) -> None:
        for i in range(5):
            await service.create_session("alice", f"Session {i}", "local")
        sessions = await service.list_sessions("alice", "local", limit=2)
        assert len(sessions) == 2

    @pytest.mark.asyncio
    async def test_list_sessions_offset(self, service) -> None:
        for i in range(5):
            await service.create_session("alice", f"Session {i}", "local")
        all_sessions = await service.list_sessions("alice", "local")
        offset_sessions = await service.list_sessions("alice", "local", limit=2, offset=2)
        assert len(offset_sessions) == 2
        assert offset_sessions[0].id == all_sessions[2].id
        assert offset_sessions[1].id == all_sessions[3].id

    @pytest.mark.asyncio
    async def test_list_sessions_offset_past_end(self, service) -> None:
        await service.create_session("alice", "Only One", "local")
        sessions = await service.list_sessions("alice", "local", offset=10)
        assert sessions == []

    @pytest.mark.asyncio
    async def test_get_messages_limit(self, service) -> None:
        session = await service.create_session("alice", "Chat", "local")
        for i in range(5):
            await service.add_message(session.id, "user", f"Message {i}", writer_principal="route_user_message")
        messages = await service.get_messages(session.id, limit=3)
        assert len(messages) == 3
        assert messages[0].content == "Message 0"

    @pytest.mark.asyncio
    async def test_get_messages_offset(self, service) -> None:
        session = await service.create_session("alice", "Chat", "local")
        for i in range(5):
            await service.add_message(session.id, "user", f"Message {i}", writer_principal="route_user_message")
        messages = await service.get_messages(session.id, limit=2, offset=3)
        assert len(messages) == 2
        assert messages[0].content == "Message 3"
        assert messages[1].content == "Message 4"

    @pytest.mark.asyncio
    async def test_get_state_versions_limit(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        for _ in range(5):
            await service.save_composition_state(session.id, CompositionStateData(is_valid=False), provenance="session_seed")
        versions = await service.get_state_versions(session.id, limit=2)
        assert len(versions) == 2
        assert versions[0].version == 1
        assert versions[1].version == 2

    @pytest.mark.asyncio
    async def test_get_state_versions_offset(self, service) -> None:
        session = await service.create_session("alice", "Pipeline", "local")
        for _ in range(5):
            await service.save_composition_state(session.id, CompositionStateData(is_valid=False), provenance="session_seed")
        versions = await service.get_state_versions(session.id, limit=2, offset=3)
        assert len(versions) == 2
        assert versions[0].version == 4
        assert versions[1].version == 5


def _admit_durable_ingress(service, session_id, *, operation_id, content, requested_state_id):
    from elspeth.web.coordination.rate_limit_authority import ComposerQuotaAdmission, RepositoryRateLimitAuthority

    authority = ComposerAsyncOperationAuthority(
        service._engine, owner_instance_id=service.session_operation_owner_instance_id, claim_lease_seconds=30
    )
    request = SendMessageRequest(operation_id=str(operation_id), content=content, state_id=requested_state_id)
    record, fresh = authority.admit(
        quota=ComposerQuotaAdmission(
            RepositoryRateLimitAuthority(service._engine, signing_key=b"service-test-quota-key-32-bytes!!"), 10000
        ),
        session_id=session_id,
        operation_id=request.operation_id,
        kind="compose_message",
        request_hash=composer_operation_request_hash(session_id=session_id, kind="compose_message", request=request),
        actor_user_id="alice",
        request_id=None,
        base_state_id=requested_state_id,
        request_json=request.model_dump_json(),
        deadline_seconds=180,
        max_nonterminal=64,
        auth_provider_type="local",
    )
    return authority, record, fresh


async def _durable_ingress(
    service, session_id, role, content, *, operation_id, requested_state_id, writer_principal, composition_state_id=None
):
    authority, _record, fresh = _admit_durable_ingress(
        service, session_id, operation_id=operation_id, content=content, requested_state_id=requested_state_id
    )
    if fresh:
        (claim,) = authority.claim_next(limit=1)
        context = service.session_operation_authority.start_composer_async_operation(
            claim, owner_instance_id=service.session_operation_owner_instance_id, lease_seconds=30, auth_provider_type="local"
        )
        running = ComposerOperationRunning(claim=claim, session_operation_context=context)
    else:
        # A failed ingress transaction leaves the same running identity with
        # no bound user, so its owner can retry this write without starting a job.
        from elspeth.web.coordination.contracts import SessionOperationContext, SessionOperationFence
        from elspeth.web.sessions.composer_operations import ComposerOperationClaim
        from elspeth.web.sessions.models import composer_async_operations_table

        with service._engine.connect() as conn:
            row = conn.execute(
                select(composer_async_operations_table).where(
                    composer_async_operations_table.c.session_id == str(session_id),
                    composer_async_operations_table.c.operation_id == str(operation_id),
                )
            ).one()
        claim = ComposerOperationClaim(
            session_id=session_id, operation_id=str(operation_id), claim_token=row.claim_token, attempt=row.attempt
        )
        context = SessionOperationContext(
            fence=SessionOperationFence(
                session_id=str(session_id),
                operation_id=row.session_operation_id,
                lease_token=row.session_operation_lease_token,
                operation_epoch=row.session_operation_epoch,
            ),
            operation_kind=SessionOperationKind.COMPOSE,
        )
        running = ComposerOperationRunning(claim=claim, session_operation_context=context)
    return await service.add_message_with_transcript(
        session_id,
        role,
        content,
        operation_id=operation_id,
        requested_state_id=requested_state_id,
        writer_principal=writer_principal,
        composition_state_id=composition_state_id,
        session_operation_context=context,
        running=running,
    )


class TestAddMessageWithTranscript:
    """Single-transaction write+read for the freeform send snapshot (F-1).

    ``add_message`` + ``get_messages`` as a pair reads the transcript on a
    DIFFERENT pooled connection than the insert; a stale reader (pinned
    snapshot, read/write-splitting proxy) then returns a transcript that
    does not yet contain the committed row, and the route's Tier-1
    snapshot guard fires as a false 500. ``add_message_with_transcript``
    performs both on one connection in one write-locked transaction, so
    the returned transcript ends at the inserted row by construction.
    """

    @pytest.mark.asyncio
    async def test_durable_admission_replays_original_binding_after_head_advance(self, service) -> None:
        session = await service.create_session("alice", "Durable replay", "local")
        operation_id = uuid.uuid4()
        result = await _durable_ingress(
            service,
            session.id,
            "user",
            "same text",
            operation_id=operation_id,
            requested_state_id=None,
            writer_principal="route_user_message",
        )
        from elspeth.web.coordination.contracts import SessionOperationContext, SessionOperationFence
        from elspeth.web.sessions.models import session_operation_fences_table

        with service._engine.connect() as conn:
            row = conn.execute(
                select(session_operation_fences_table).where(session_operation_fences_table.c.session_id == str(session.id))
            ).one()
        context = SessionOperationContext(
            fence=SessionOperationFence(
                session_id=str(session.id), operation_id=row.operation_id, lease_token=row.lease_token, operation_epoch=row.operation_epoch
            ),
            operation_kind=SessionOperationKind.COMPOSE,
        )
        await service.save_composition_state(
            session.id, CompositionStateData(is_valid=True), provenance="session_seed", session_operation_context=context
        )
        _, replay, fresh = _admit_durable_ingress(
            service, session.id, operation_id=operation_id, content="same text", requested_state_id=None
        )
        assert not fresh and replay.base_state_id is None and replay.user_message_id == result.message.id
        for content, state_id in (("changed", None), ("same text", uuid.uuid4())):
            with pytest.raises(ComposerOperationConflictError):
                _admit_durable_ingress(service, session.id, operation_id=operation_id, content=content, requested_state_id=state_id)
        assert len(await service.get_messages(session.id, limit=None)) == 1

    @pytest.mark.asyncio
    async def test_ingress_receipt_writer_requires_same_connection_lock_and_live_compose_fence(self, engine, service) -> None:
        session = await service.create_session("alice", "Receipt authority", "local")
        message = await service.add_message(session.id, "user", "canonical", writer_principal="route_user_message")
        sid = str(session.id)

        def insert_receipt(conn, context) -> None:
            service._insert_message_ingress_receipt(
                conn,
                session_id=sid,
                operation_id=str(uuid.uuid4()),
                user_message_id=str(message.id),
                requested_state_id=None,
                created_at=datetime.now(UTC),
                session_operation_context=context,
            )

        compose_context = service.session_operation_authority.acquire(
            session_id=session.id,
            operation_kind=SessionOperationKind.COMPOSE,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
        )
        try:
            with service._session_process_locked_begin(sid) as conn, pytest.raises(RuntimeError, match="_session_write_lock"):
                insert_receipt(conn, compose_context)
        finally:
            service.session_operation_authority.release(compose_context)

        with (
            service._session_process_locked_begin(sid) as conn,
            service._session_write_lock(conn, sid),
            pytest.raises(SessionOperationFenceLost),
        ):
            insert_receipt(conn, compose_context)

        proposal_context = service.session_operation_authority.acquire(
            session_id=session.id,
            operation_kind=SessionOperationKind.PROPOSAL,
            owner_instance_id=service.session_operation_owner_instance_id,
            lease_seconds=service.session_operation_lease_seconds,
        )
        try:
            with (
                service._session_process_locked_begin(sid) as conn,
                service._session_write_lock(conn, sid),
                pytest.raises(SessionOperationFenceLost),
            ):
                insert_receipt(conn, proposal_context)
        finally:
            service.session_operation_authority.release(proposal_context)

        with engine.connect() as conn:
            assert conn.execute(select(func.count()).select_from(message_ingress_receipts_table)).scalar_one() == 0

    @pytest.mark.asyncio
    async def test_returns_inserted_record_and_full_ordered_transcript(self, service) -> None:
        session = await service.create_session("alice", "Combined", "local")
        await service.add_message(session.id, "user", "First", writer_principal="route_user_message")
        await service.add_message(session.id, "assistant", "Second", writer_principal="compose_loop")

        result = await _durable_ingress(
            service,
            session.id,
            "user",
            "Third",
            operation_id=uuid.uuid4(),
            requested_state_id=None,
            writer_principal="route_user_message",
        )
        assert isinstance(result, MessageIngressFresh)
        record, transcript = result.message, result.transcript
        assert isinstance(transcript, tuple)

        assert record.role == "user"
        assert record.content == "Third"
        assert record.writer_principal == "route_user_message"
        assert [message.content for message in transcript] == ["First", "Second", "Third"]
        assert transcript[-1].id == record.id
        sequence_numbers = [message.sequence_no for message in transcript]
        assert sequence_numbers == sorted(sequence_numbers)
        # The transcript is exactly what a fresh get_messages would return.
        assert tuple(await service.get_messages(session.id, limit=None)) == transcript

    @pytest.mark.asyncio
    async def test_receipt_insert_failure_rolls_back_message_and_same_key_can_retry(self, engine, service) -> None:
        session = await service.create_session("alice", "Rollback", "local")
        request_id = uuid.uuid4()

        def reject_receipt(conn, cursor, statement, parameters, context, executemany) -> None:
            if statement.lstrip().upper().startswith("INSERT INTO MESSAGE_INGRESS_RECEIPTS"):
                raise RuntimeError("controlled receipt failure")

        event.listen(engine, "before_cursor_execute", reject_receipt)
        try:
            with pytest.raises(RuntimeError, match="controlled receipt failure"):
                await _durable_ingress(
                    service,
                    session.id,
                    "user",
                    "retry me",
                    operation_id=request_id,
                    requested_state_id=None,
                    writer_principal="route_user_message",
                )
        finally:
            event.remove(engine, "before_cursor_execute", reject_receipt)
        assert await service.get_messages(session.id, limit=None) == []
        retry = await _durable_ingress(
            service,
            session.id,
            "user",
            "retry me",
            operation_id=request_id,
            requested_state_id=None,
            writer_principal="route_user_message",
        )
        assert isinstance(retry, MessageIngressFresh)
        assert retry.message.sequence_no == 1

    @pytest.mark.asyncio
    async def test_receipt_is_immutable_same_session_and_cascades_on_session_delete(self, engine, service) -> None:
        first = await service.create_session("alice", "First", "local")
        second = await service.create_session("alice", "Second", "local")
        request_id = uuid.uuid4()
        fresh = await _durable_ingress(
            service,
            first.id,
            "user",
            "first",
            operation_id=request_id,
            requested_state_id=None,
            writer_principal="route_user_message",
        )
        assert isinstance(fresh, MessageIngressFresh)
        with engine.begin() as conn:
            with pytest.raises(IntegrityError), conn.begin_nested():
                conn.execute(
                    insert(message_ingress_receipts_table).values(
                        session_id=str(second.id),
                        operation_id=str(uuid.uuid4()),
                        user_message_id=str(fresh.message.id),
                        requested_state_id=None,
                        created_at=datetime.now(UTC),
                    )
                )
            with pytest.raises(IntegrityError), conn.begin_nested():
                conn.execute(
                    update(message_ingress_receipts_table)
                    .where(message_ingress_receipts_table.c.session_id == str(first.id))
                    .values(requested_state_id=None)
                )
            with pytest.raises(IntegrityError), conn.begin_nested():
                conn.execute(delete(message_ingress_receipts_table).where(message_ingress_receipts_table.c.session_id == str(first.id)))
        with engine.begin() as conn:
            conn.execute(delete(sessions_table).where(sessions_table.c.id == str(first.id)))
        with engine.connect() as conn:
            assert (
                conn.scalar(
                    select(func.count())
                    .select_from(message_ingress_receipts_table)
                    .where(message_ingress_receipts_table.c.session_id == str(first.id))
                )
                == 0
            )

    @pytest.mark.asyncio
    async def test_same_client_key_is_scoped_to_session(self, service) -> None:
        first = await service.create_session("alice", "First", "local")
        second = await service.create_session("alice", "Second", "local")
        request_id = uuid.uuid4()
        first_result = await _durable_ingress(
            service,
            first.id,
            "user",
            "first content",
            operation_id=request_id,
            requested_state_id=None,
            writer_principal="route_user_message",
        )
        second_result = await _durable_ingress(
            service,
            second.id,
            "user",
            "second content",
            operation_id=request_id,
            requested_state_id=None,
            writer_principal="route_user_message",
        )
        assert isinstance(first_result, MessageIngressFresh)
        assert isinstance(second_result, MessageIngressFresh)
        assert first_result.message.id != second_result.message.id

    @pytest.mark.asyncio
    async def test_persists_pre_send_state_provenance(self, service) -> None:
        session = await service.create_session("alice", "Provenance", "local")
        state = await service.save_composition_state(session.id, CompositionStateData(is_valid=True), provenance="session_seed")

        result = await _durable_ingress(
            service,
            session.id,
            "user",
            "hello",
            operation_id=uuid.uuid4(),
            requested_state_id=state.id,
            composition_state_id=state.id,
            writer_principal="route_user_message",
        )
        assert isinstance(result, MessageIngressFresh)
        record, transcript = result.message, result.transcript

        assert record.composition_state_id == state.id
        assert transcript[-1].composition_state_id == state.id

    @pytest.mark.asyncio
    async def test_rejects_cross_session_composition_state(self, service) -> None:
        """Parity with add_message: the _assert_state_in_session guard fires."""
        s1 = await service.create_session("alice", "One", "local")
        s2 = await service.create_session("alice", "Two", "local")
        foreign_state = await service.save_composition_state(s2.id, CompositionStateData(is_valid=True), provenance="session_seed")

        with pytest.raises(ComposerOperationPreconditionRefused):
            await _durable_ingress(
                service,
                s1.id,
                "user",
                "hello",
                operation_id=uuid.uuid4(),
                requested_state_id=foreign_state.id,
                composition_state_id=foreign_state.id,
                writer_principal="route_user_message",
            )

        assert await service.get_messages(s1.id, limit=None) == []

    @pytest.mark.asyncio
    async def test_bumps_session_updated_at(self, service) -> None:
        session = await service.create_session("alice", "Updated", "local")

        await _durable_ingress(
            service,
            session.id,
            "user",
            "hello",
            operation_id=uuid.uuid4(),
            requested_state_id=None,
            writer_principal="route_user_message",
        )

        refreshed = await service.get_session(session.id)
        assert refreshed.updated_at >= session.updated_at

    @pytest.mark.asyncio
    async def test_combined_read_sees_its_own_write_despite_pinned_stale_snapshot(self, tmp_path) -> None:
        """T1 (SQLite WAL variant of the pinned-snapshot stale reader).

        A second connection holds an open read transaction whose WAL
        snapshot predates the write. That stale view stays stale across
        the commit — the faithful reproduction of the production read-
        after-write split — while the combined method's same-transaction
        read contains its own insert. Asserting on the combined method's
        OWN read (not on the stale reader healing) is the non-vacuous
        post-fix contract.
        """
        engine = create_session_engine(f"sqlite:///{tmp_path / 'stale-reader-sessions.db'}")
        initialize_session_schema(engine)
        with engine.begin() as conn:
            ensure_test_identity(conn, identity_id="alice")
        try:
            service = FencedSessionServiceHarness(
                engine,
                telemetry=build_sessions_telemetry(),
                log=structlog.get_logger("test.stale-reader"),
            )
            session = await service.create_session("alice", "Stale", "local")
            await service.add_message(session.id, "user", "seed", writer_principal="route_user_message")

            def _count(conn) -> int:
                return conn.execute(
                    select(func.count()).select_from(chat_messages_table).where(chat_messages_table.c.session_id == str(session.id))
                ).scalar_one()

            stale_reader = engine.connect()
            try:
                # First read opens the deferred transaction and pins the
                # WAL snapshot at one seed row.
                assert _count(stale_reader) == 1

                result = await _durable_ingress(
                    service,
                    session.id,
                    "user",
                    "hello",
                    operation_id=uuid.uuid4(),
                    requested_state_id=None,
                    writer_principal="route_user_message",
                )
                assert isinstance(result, MessageIngressFresh)
                record, transcript = result.message, result.transcript

                # The pinned snapshot still cannot see the committed
                # insert — the stale-reader condition is real...
                assert _count(stale_reader) == 1
                # ...and irrelevant: the combined method read its own
                # write inside the insert's transaction.
                assert [message.content for message in transcript] == ["seed", "hello"]
                assert transcript[-1].id == record.id
            finally:
                stale_reader.rollback()
                stale_reader.close()
        finally:
            engine.dispose()

    @pytest.mark.asyncio
    async def test_insert_and_transcript_select_share_one_connection_and_transaction(self, tmp_path) -> None:
        """Pin the MECHANISM, not just the outcome: one connection, one txn.

        The sibling tests prove the returned transcript contains the insert;
        this one proves HOW — the ``INSERT INTO chat_messages`` and the
        transcript ``SELECT`` execute on the same DBAPI connection with no
        commit between them. A regression that reintroduced a second pooled
        connection (or committed the insert before reading) could still pass
        the outcome tests on dialects without a stale reader; this listener
        pin goes red on the split itself.
        """
        engine = create_session_engine(f"sqlite:///{tmp_path / 'one-conn-sessions.db'}")
        initialize_session_schema(engine)
        with engine.begin() as conn:
            ensure_test_identity(conn, identity_id="alice")
        try:
            service = FencedSessionServiceHarness(
                engine,
                telemetry=build_sessions_telemetry(),
                log=structlog.get_logger("test.one-conn"),
            )
            session = await service.create_session("alice", "OneConn", "local")
            await service.add_message(session.id, "user", "seed", writer_principal="route_user_message")

            # One ordered event log: cursor executions tagged with their
            # DBAPI connection id, interleaved with commit markers.
            events: list[tuple[str, int, str]] = []

            def record_statement(conn, cursor, statement, parameters, context, executemany) -> None:
                events.append(("execute", id(conn.connection.dbapi_connection), statement))

            def record_commit(conn) -> None:
                events.append(("commit", id(conn.connection.dbapi_connection), "COMMIT"))

            event.listen(engine, "before_cursor_execute", record_statement)
            event.listen(engine, "commit", record_commit)
            try:
                result = await _durable_ingress(
                    service,
                    session.id,
                    "user",
                    "hello",
                    operation_id=uuid.uuid4(),
                    requested_state_id=None,
                    writer_principal="route_user_message",
                )
                assert isinstance(result, MessageIngressFresh)
                record, transcript = result.message, result.transcript
            finally:
                event.remove(engine, "before_cursor_execute", record_statement)
                event.remove(engine, "commit", record_commit)

            assert transcript[-1].id == record.id  # sanity: the outcome still holds

            insert_indices = [
                index
                for index, (kind, _conn_id, statement) in enumerate(events)
                if kind == "execute" and statement.lstrip().upper().startswith("INSERT INTO CHAT_MESSAGES")
            ]
            assert len(insert_indices) == 1, [entry[2] for entry in events]
            insert_index = insert_indices[0]
            transcript_select_indices = [
                index
                for index, (kind, _conn_id, statement) in enumerate(events)
                if kind == "execute"
                and statement.lstrip().upper().startswith("SELECT")
                and "chat_messages" in statement
                and "ORDER BY chat_messages.sequence_no" in statement
            ]
            assert len(transcript_select_indices) == 1, [entry[2] for entry in events]
            select_index = transcript_select_indices[0]

            # The read follows the write...
            assert insert_index < select_index
            # ...on the SAME DBAPI connection...
            assert events[insert_index][1] == events[select_index][1]
            # ...with no commit in between: the SELECT ran inside the
            # insert's own transaction, which is the read-your-own-write
            # guarantee the docstring claims.
            between = events[insert_index + 1 : select_index]
            assert all(kind != "commit" for kind, _conn_id, _statement in between), [entry[:2] for entry in between]
        finally:
            engine.dispose()


class TestCreateRunSessionLockDomain:
    """Run admission must share the same-session custody lock domain.

    ``_execute_update_blob`` / ``_execute_delete_blob`` evaluate their
    active-run guards inside ``locked_session_transaction`` and rely on run
    admission being mutually exclusive with that lock: if ``create_run``
    commits through a bare ``engine.begin()`` instead, the blob mutation and
    the run INSERT can each pass their guards concurrently (the PostgreSQL
    advisory lock never blocks the unlocked INSERT), letting a run capture a
    blob mid-mutation (elspeth-3d1d1fcb6c).
    """

    def test_create_run_waits_for_session_custody_lock(self, tmp_path) -> None:
        engine = create_session_engine(f"sqlite:///{tmp_path / 'sessions.db'}")
        initialize_session_schema(engine)
        with engine.begin() as conn:
            ensure_test_identity(conn, identity_id="alice")
        service = FencedSessionServiceHarness(
            engine,
            telemetry=build_sessions_telemetry(),
            log=structlog.get_logger("test"),
        )
        session = asyncio.run(service.create_session("alice", "Lock domain", "local"))
        state = asyncio.run(
            service.save_composition_state(
                session.id,
                CompositionStateData(is_valid=True),
                provenance="session_seed",
            )
        )

        lock_held = threading.Event()
        release = threading.Event()
        run_created = threading.Event()
        failures: list[BaseException] = []

        def hold_custody_lock() -> None:
            try:
                with locked_session_transaction(engine, str(session.id)):
                    lock_held.set()
                    if not release.wait(timeout=10):
                        raise TimeoutError("custody lock holder was never released")
            except BaseException as exc:  # pragma: no cover - failure diagnostics
                failures.append(exc)
                lock_held.set()

        def admit_run() -> None:
            try:
                asyncio.run(service.create_run(session.id, state.id))
            except BaseException as exc:  # pragma: no cover - failure diagnostics
                failures.append(exc)
            finally:
                run_created.set()

        holder = threading.Thread(target=hold_custody_lock, name="custody-lock-holder")
        holder.start()
        assert lock_held.wait(timeout=5)
        runner = threading.Thread(target=admit_run, name="run-admitter")
        runner.start()
        try:
            assert not run_created.wait(timeout=1.0), (
                "create_run committed while the session custody lock was held; run admission escaped the blob/run lock domain"
            )
        finally:
            release.set()
            holder.join(timeout=10)
            runner.join(timeout=10)

        assert run_created.wait(timeout=10)
        assert failures == []
        active = asyncio.run(service.get_active_run(session.id))
        assert active is not None
        assert active.status == "pending"
