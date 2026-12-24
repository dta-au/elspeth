"""Tests for the PLURAL authoritative blob binding (elspeth-0c6a343921).

``set_source_from_blobs`` accepts blob IDs only; every persisted ``blobs``
entry field is resolved from the session's authoritative records. The whole
list is validated atomically — one malformed, missing, duplicated, foreign,
non-ready, or inconsistent member fails the complete call with NO
composition mutation — and binary blobs are never UTF-8 decoded.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest
import structlog
from sqlalchemy import insert
from sqlalchemy.pool import StaticPool

from elspeth.contracts.composer_effect_receipts import UserRequest
from elspeth.contracts.session_operation import SessionOperationKind
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.composer.protocol import ToolArgumentError
from elspeth.web.composer.state import CompositionState, PipelineMetadata
from elspeth.web.sessions.engine import create_session_engine
from elspeth.web.sessions.models import sessions_table
from elspeth.web.sessions.schema import initialize_session_schema
from elspeth.web.sessions.telemetry import build_sessions_telemetry
from tests.fixtures.identities import ensure_test_identity
from tests.fixtures.resource_identity import UUID_SPELLINGS, uuid_spelling
from tests.helpers.composer_tool_calls import call_declared_tool
from tests.helpers.session_fences import fenced_operation_context
from tests.unit.web.sessions.session_test_authority import FencedSessionServiceHarness

from .test_tools import _mock_catalog, _trained_tool_context


def _catalog_with_blob_rows():
    from elspeth.web.catalog.schemas import PluginSummary

    catalog = _mock_catalog()
    catalog.list_sources.return_value = [
        *catalog.list_sources.return_value,
        PluginSummary(name="blob_rows", description="Blob custody rows", plugin_type="source", config_fields=[]),
    ]
    return catalog


_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
_JPEG = b"\xff\xd8\xff\xe0" + b"\x01" * 16


def _empty_state() -> CompositionState:
    return CompositionState(source=None, nodes=(), edges=(), outputs=(), metadata=PipelineMetadata(), version=1)


@pytest.fixture
def harness(tmp_path):
    engine = create_session_engine(
        "sqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    initialize_session_schema(engine)
    with engine.begin() as conn:
        ensure_test_identity(conn, identity_id="alice")
    FencedSessionServiceHarness(engine, telemetry=build_sessions_telemetry(), log=structlog.get_logger("test"))
    blob_service = BlobServiceImpl(engine, tmp_path)
    session_id = str(uuid4())
    from datetime import UTC, datetime

    with engine.begin() as conn:
        conn.execute(
            insert(sessions_table).values(
                id=session_id,
                user_id="alice",
                auth_provider_type="local",
                title="plural binding",
                created_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
            )
        )
    return engine, blob_service, session_id


def _create_ready_blob(harness, *, content: bytes, filename: str, mime_type: str) -> str:
    import asyncio

    engine, blob_service, session_id = harness
    from uuid import UUID

    with fenced_operation_context(engine, session_id, operation_kind=SessionOperationKind.CREATE) as create_context:
        record = asyncio.run(
            blob_service.create_blob(
                session_id=UUID(session_id),
                filename=filename,
                content=content,
                mime_type=mime_type,  # type: ignore[arg-type]
                created_by="user",
                source_description="uploaded",
                session_operation_context=create_context,
                origin=UserRequest(),
            )
        )
    return str(record.id)


def _first_error(result) -> str:
    return result.validation.errors[0].message if result.validation and result.validation.errors else ""


def _run(harness, arguments: dict[str, Any], state: CompositionState | None = None):
    engine, _, session_id = harness
    context = _trained_tool_context(_catalog_with_blob_rows(), session_engine=engine, session_id=session_id)
    return call_declared_tool("set_source_from_blobs", arguments, state or _empty_state(), context)


class TestSetSourceFromBlobs:
    @pytest.mark.parametrize("destination", ["discard", "missing-quarantine"])
    def test_destination_error_is_structured_without_redundant_note(self, harness, destination: str) -> None:
        blob_id = _create_ready_blob(harness, content=_PNG, filename="page.png", mime_type="image/png")
        result = _run(harness, {"blob_ids": [blob_id], "on_success": "documents", "on_validation_failure": destination})

        assert result.success, _first_error(result)
        assert "note" not in result.data
        assert result.data["source_blobs"][0]["blob_id"] == blob_id
        codes = [entry.error_code for entry in result.validation.errors]
        assert codes.count("quarantine_unknown_output") == (0 if destination == "discard" else 1)

    def test_binds_ready_blobs_in_order_with_authoritative_fields(self, harness) -> None:
        import hashlib

        png_id = _create_ready_blob(harness, content=_PNG, filename="page-1.png", mime_type="image/png")
        jpg_id = _create_ready_blob(harness, content=_JPEG, filename="page-2.jpg", mime_type="image/jpeg")

        result = _run(harness, {"blob_ids": [jpg_id, png_id], "on_success": "documents", "on_validation_failure": "discard"})

        assert result.success, _first_error(result)
        source = result.updated_state.sources["source"]
        assert source.plugin == "blob_rows"
        assert source.on_success == "documents"
        entries = source.options["blobs"]
        assert [entry["blob_id"] for entry in entries] == [jpg_id, png_id]
        assert entries[0] == {
            "blob_id": jpg_id,
            "payload_ref": hashlib.sha256(_JPEG).hexdigest(),
            "filename": "page-2.jpg",
            "mime_type": "image/jpeg",
            "size_bytes": len(_JPEG),
        }
        # A source guarantees what it knows (elspeth-da68332faf, adjudicated
        # 2026-08-27): blob_rows fabricates every row as exactly the plugin's
        # five fixed custody fields (blob_rows.py load() row construction), so
        # the bind stamps the complete PLUGIN-CONTRACT guarantee — this is not
        # a sample-header inference and sits outside the uploaded-source
        # exclusion.
        schema = source.options["schema"]
        assert set(schema) == {"mode", "guaranteed_fields"}
        assert schema["mode"] == "observed"
        assert list(schema["guaranteed_fields"]) == ["blob_id", "blob_ref", "blob_filename", "blob_mime_type", "blob_size_bytes"]
        # Bounded audit payload only — never storage paths or content.
        payloads = result.data["source_blobs"]
        assert [p["blob_id"] for p in payloads] == [jpg_id, png_id]
        assert all("storage_path" not in p for p in payloads)

    def test_missing_blob_fails_whole_call_without_mutation(self, harness) -> None:
        png_id = _create_ready_blob(harness, content=_PNG, filename="p.png", mime_type="image/png")
        state = _empty_state()

        result = _run(harness, {"blob_ids": [png_id, str(uuid4())], "on_success": "docs", "on_validation_failure": "discard"}, state)

        assert not result.success
        assert "not found" in _first_error(result)
        assert result.updated_state is state or result.updated_state.sources == {}

    def test_foreign_session_blob_reads_as_missing(self, harness, tmp_path) -> None:
        engine, blob_service, _ = harness
        from datetime import UTC, datetime

        other_session = str(uuid4())
        with engine.begin() as conn:
            ensure_test_identity(conn, identity_id="mallory")
            conn.execute(
                insert(sessions_table).values(
                    id=other_session,
                    user_id="mallory",
                    auth_provider_type="local",
                    title="other",
                    created_at=datetime.now(UTC),
                    updated_at=datetime.now(UTC),
                )
            )
        import asyncio
        from uuid import UUID

        with fenced_operation_context(engine, other_session, operation_kind=SessionOperationKind.CREATE) as foreign_context:
            foreign = asyncio.run(
                blob_service.create_blob(
                    session_id=UUID(other_session),
                    filename="secret.png",
                    content=_PNG,
                    mime_type="image/png",  # type: ignore[arg-type]
                    created_by="user",
                    session_operation_context=foreign_context,
                    origin=UserRequest(),
                )
            )

        result = _run(harness, {"blob_ids": [str(foreign.id)], "on_success": "docs", "on_validation_failure": "discard"})

        assert not result.success
        assert "not found" in _first_error(result)
        # The failure must not disclose the foreign blob's metadata.
        assert "secret.png" not in repr(result.data)

    def test_pending_blob_rejected(self, harness) -> None:
        engine, blob_service, session_id = harness
        from uuid import UUID

        from tests.unit.web.blobs.test_service import _seed_pending_blob

        pending = _seed_pending_blob(engine, blob_service, UUID(session_id), "out.csv")

        result = _run(harness, {"blob_ids": [str(pending.id)], "on_success": "docs", "on_validation_failure": "discard"})

        assert not result.success
        assert "not ready" in _first_error(result)

    def test_duplicate_request_ids_rejected(self, harness) -> None:
        png_id = _create_ready_blob(harness, content=_PNG, filename="p.png", mime_type="image/png")

        result = _run(harness, {"blob_ids": [png_id, png_id], "on_success": "docs", "on_validation_failure": "discard"})

        assert not result.success
        assert "Duplicate blob id" in _first_error(result)

    @pytest.mark.parametrize("spelling", UUID_SPELLINGS)
    def test_equivalent_selector_duplicates_leave_existing_binding_unchanged(self, harness, spelling) -> None:
        blob_id = _create_ready_blob(harness, content=_PNG, filename="p.png", mime_type="image/png")
        prior = _run(harness, {"blob_ids": [blob_id], "on_success": "docs", "on_validation_failure": "discard"}).updated_state
        result = _run(
            harness,
            {"blob_ids": [blob_id, uuid_spelling(blob_id, spelling)], "on_success": "changed", "on_validation_failure": "discard"},
            prior,
        )
        assert not result.success
        assert result.validation.errors[0].error_code == "source_blob_duplicate"
        assert "Duplicate blob id" in _first_error(result)
        assert result.updated_state is prior

    def test_duplicate_content_across_blobs_rejected(self, harness) -> None:
        first = _create_ready_blob(harness, content=_PNG, filename="a.png", mime_type="image/png")
        second = _create_ready_blob(harness, content=_PNG, filename="b.png", mime_type="image/png")

        result = _run(harness, {"blob_ids": [first, second], "on_success": "docs", "on_validation_failure": "discard"})

        assert not result.success
        assert "same content" in _first_error(result)

    def test_caller_supplied_blobs_option_rejected(self, harness) -> None:
        png_id = _create_ready_blob(harness, content=_PNG, filename="p.png", mime_type="image/png")

        result = _run(
            harness,
            {
                "blob_ids": [png_id],
                "on_success": "docs",
                "on_validation_failure": "discard",
                "options": {"blobs": [{"blob_id": "forged", "payload_ref": "a" * 64}]},
            },
        )

        assert not result.success
        assert _first_error(result) == (
            "set_source_from_blobs must not be called with 'blobs' in source options. "
            "The plural blob binding is resolved from session blob records by set_source_from_blobs; "
            "bind or rebind blobs through that tool instead of authoring the list directly."
        )

    def test_malformed_uuid_rejected(self, harness) -> None:
        result = _run(harness, {"blob_ids": ["not-a-uuid"], "on_success": "docs", "on_validation_failure": "discard"})
        assert not result.success

    def test_empty_blob_ids_is_an_argument_error(self, harness) -> None:
        with pytest.raises(ToolArgumentError):
            _run(harness, {"blob_ids": [], "on_success": "docs", "on_validation_failure": "discard"})

    def test_named_source_binding(self, harness) -> None:
        png_id = _create_ready_blob(harness, content=_PNG, filename="p.png", mime_type="image/png")

        result = _run(
            harness,
            {"blob_ids": [png_id], "on_success": "docs", "source_name": "documents", "on_validation_failure": "discard"},
        )

        assert result.success, _first_error(result)
        assert "documents" in result.updated_state.sources
