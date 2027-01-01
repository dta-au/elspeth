"""Composer file edits respect the stored MIME type at preview and execution."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest
from sqlalchemy import select, update

from elspeth.contracts.blobs import ALLOWED_MIME_TYPES, STORAGE_MIME_TYPES, StorageMimeType
from elspeth.contracts.composer_audit import ComposerToolStatus
from elspeth.web.blobs.routes import create_blobs_router
from elspeth.web.blobs.service import BlobServiceImpl
from elspeth.web.composer.protocol import ComposerResult
from elspeth.web.composer.tools import blobs
from elspeth.web.sessions.converters import state_from_record
from elspeth.web.sessions.models import (
    blob_replacement_cleanups_table,
    blobs_table,
    composer_tool_effect_receipts_table,
    proposal_blob_effect_receipts_table,
)
from elspeth.web.sessions.protocol import ComposerTrustMode
from tests.integration.web.composer.test_freeform_proposal_prevalidation import _raw_tool_turn, _ScriptedProvider
from tests.integration.web.composer.test_proposal_admission import _accept, _compose, _workspace
from tests.unit.web.blobs.test_routes import _JPEG_BYTES, _PDF_BYTES, _PNG_BYTES, _upload_blob
from tests.unit.web.composer.conftest import _FakeLLMResponse
from tests.unit.web.composer.test_set_source_from_blobs import _empty_state
from tests.unit.web.execution.test_validate_blob_inline import _ready_blob_record

_REPLACEMENT = "New file contents"
_PDF = ("document.pdf", "application/pdf", _PDF_BYTES)
_TEXT = ("note.txt", "text/plain", b"Original note")


def _row(ws: SimpleNamespace, blob_id: str) -> dict[str, Any]:
    with ws.sessions._engine.connect() as conn:
        return dict(conn.execute(select(blobs_table).where(blobs_table.c.id == blob_id)).mappings().one())


def _upload(ws: SimpleNamespace, filename: str, mime_type: str, original: bytes) -> dict[str, Any]:
    ws.app.state.blob_service = BlobServiceImpl(ws.sessions._engine, ws.tmp_path)
    ws.app.include_router(create_blobs_router())
    uploaded = _upload_blob(ws.client, str(ws.session.id), original, filename, mime_type)
    row = _row(ws, uploaded["id"])
    assert row["mime_type"] == mime_type
    return row


def _assistant_file(ws: SimpleNamespace, filename: str, mime_type: str, original: bytes) -> dict[str, Any]:
    row = _upload(ws, filename, mime_type, original)
    with ws.sessions._engine.begin() as conn:
        conn.execute(update(blobs_table).where(blobs_table.c.id == row["id"]).values(created_by="assistant"))
    return _row(ws, row["id"])


def _preferences(ws: SimpleNamespace, mode: ComposerTrustMode) -> None:
    response = ws.client.patch(f"/api/sessions/{ws.session.id}/composer/preferences", json={"trust_mode": mode, "density_default": "high"})
    assert response.status_code == 200, response.text
    assert response.json()["trust_mode"] == mode


def _assert_bytes(ws: SimpleNamespace, row: dict[str, Any], expected: bytes) -> None:
    assert Path(row["storage_path"]).read_bytes() == expected
    response = ws.client.get(f"/api/sessions/{ws.session.id}/blobs/{row['id']}/content")
    assert response.status_code == 200, response.text
    assert response.content == expected


def _assert_unchanged(ws: SimpleNamespace, before: dict[str, Any], original: bytes) -> None:
    blob_id = before["id"]
    assert _row(ws, blob_id) == before
    with ws.sessions._engine.connect() as conn:
        for table in (blob_replacement_cleanups_table, composer_tool_effect_receipts_table, proposal_blob_effect_receipts_table):
            assert conn.execute(select(table).where(table.c.blob_id == blob_id)).all() == []
    _assert_bytes(ws, before, original)


def _update(blob_id: str, content: str = _REPLACEMENT) -> _FakeLLMResponse:
    return _raw_tool_turn("edit", "update_blob", {"blob_id": blob_id, "content": content})


def _bind(blob_id: str) -> _FakeLLMResponse:
    return _raw_tool_turn(
        "bind", "set_source_from_blobs", {"blob_ids": [blob_id], "on_success": "main", "on_validation_failure": "discard"}
    )


def _assert_reason(message: str, row: dict[str, Any]) -> None:
    assert row["id"] in message and row["mime_type"] in message
    assert "update_blob" in message and "text files only" in message
    assert "nothing was changed" in message.lower() and "create_blob" in message
    assert "unbind" not in message.lower()
    assert row["filename"] not in message and _REPLACEMENT not in message


async def _refusal(ws: SimpleNamespace, row: dict[str, Any], *following: _FakeLLMResponse) -> tuple[ComposerResult, str]:
    # Keep the provider's next request so we check the answer the model receives.
    provider = _ScriptedProvider(_update(row["id"]), *following)
    with patch("litellm.acompletion", new=provider.complete):
        result: ComposerResult = await ws.composer.compose(
            ws.message.content,
            [],
            ws.state,
            session_id=str(ws.session.id),
            current_state_id=str(ws.record.id),
            user_id="alice",
            user_message_id=str(ws.message.id),
        )
    (feedback,) = [m for m in provider.message_snapshots[1] if m.get("tool_call_id") == "edit"]
    answer = json.loads(feedback["content"])
    assert answer["success"] is False
    assert await ws.sessions.list_composition_proposals(ws.session.id) == []
    return result, answer["validation"]["errors"][0]["message"]


async def _refused_update(ws: SimpleNamespace, row: dict[str, Any], *following: _FakeLLMResponse) -> ComposerResult:
    result, message = await _refusal(ws, row, *following)
    _assert_reason(message, row)
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto_commit", "explicit_approve"])
@pytest.mark.parametrize(
    ("filename", "mime_type", "original"),
    [_PDF, ("scan.png", "image/png", _PNG_BYTES), ("photo.jpg", "image/jpeg", _JPEG_BYTES)],
    ids=["pdf", "png", "jpeg"],
)
async def test_document_update_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: ComposerTrustMode, filename: str, mime_type: str, original: bytes
) -> None:
    async with _workspace(tmp_path, monkeypatch) as ws:
        row = _upload(ws, filename, mime_type, original)
        _preferences(ws, mode)
        await _refused_update(ws, row)
        _assert_unchanged(ws, row, original)


@pytest.mark.asyncio
async def test_unfinished_pdf_is_first_named_as_not_ready(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _workspace(tmp_path, monkeypatch) as ws:
        row = _upload(ws, *_PDF)
        _preferences(ws, "explicit_approve")
        with ws.sessions._engine.begin() as conn:
            conn.execute(update(blobs_table).where(blobs_table.c.id == row["id"]).values(status="pending"))

        _, message = await _refusal(ws, row)

        assert "not ready" in message and "text files only" not in message
        assert _row(ws, row["id"]) == {**row, "status": "pending"}
        assert Path(row["storage_path"]).read_bytes() == _PDF_BYTES


@pytest.mark.asyncio
async def test_acceptance_checks_current_file_type(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _workspace(tmp_path, monkeypatch) as ws:
        row = _assistant_file(ws, *_TEXT)
        await _compose(ws, _update(row["id"]))
        (proposal,) = await ws.sessions.list_composition_proposals(ws.session.id)
        assert (proposal.tool_name, proposal.status) == ("update_blob", "pending")
        _assert_unchanged(ws, row, _TEXT[2])
        # The only step outside the product changes the stored type while the proposal waits.
        with ws.sessions._engine.begin() as conn:
            conn.execute(update(blobs_table).where(blobs_table.c.id == row["id"]).values(mime_type="application/pdf"))
        before = _row(ws, row["id"])
        assert before["mime_type"] == "application/pdf"
        response = _accept(ws, proposal)
        assert response.status_code == 422, response.text
        _assert_reason(response.json()["detail"]["detail"], before)
        (reloaded,) = await ws.sessions.list_composition_proposals(ws.session.id)
        assert (reloaded.id, reloaded.status) == (proposal.id, "rejected")
        _assert_unchanged(ws, before, _TEXT[2])


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto_commit", "explicit_approve"])
async def test_bound_pdf_gets_file_type_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: ComposerTrustMode) -> None:
    async with _workspace(tmp_path, monkeypatch) as ws:
        row = _upload(ws, *_PDF)
        _preferences(ws, "auto_commit")
        await _compose(ws, _bind(row["id"]))
        ws.record = await ws.sessions.get_current_state(ws.session.id)
        assert ws.record is not None
        ws.state = state_from_record(ws.record)
        assert ws.state.sources["source"].options["blobs"][0]["blob_id"] == row["id"]
        _preferences(ws, mode)
        await _refused_update(ws, row)
        _assert_unchanged(ws, row, _PDF_BYTES)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto_commit", "explicit_approve"])
@pytest.mark.parametrize(
    ("filename", "mime_type", "original", "replacement"),
    [
        (*_TEXT, _REPLACEMENT),
        ("rows.csv", "text/csv", b"a,b,c\n1,2,3\n", "a,b,c\n4,5,6\n"),
        ("data.json", "application/json", b'{"value":1}', '{"value":2}'),
    ],
    ids=["plain", "csv", "json"],
)
async def test_text_update(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: ComposerTrustMode,
    filename: str,
    mime_type: str,
    original: bytes,
    replacement: str,
) -> None:
    async with _workspace(tmp_path, monkeypatch) as ws:
        row = _assistant_file(ws, filename, mime_type, original)
        _preferences(ws, mode)
        result = await _compose(ws, _update(row["id"], replacement))
        (invocation,) = result.tool_invocations
        assert invocation.status is ComposerToolStatus.SUCCESS
        proposals = await ws.sessions.list_composition_proposals(ws.session.id)
        if mode == "explicit_approve":
            (proposal,) = proposals
            assert (proposal.tool_name, proposal.status) == ("update_blob", "pending")
            _assert_unchanged(ws, row, original)
            response = _accept(ws, proposal)
            assert response.status_code == 200, response.text
            assert response.json()["status"] == "committed"
        else:
            assert proposals == []
        _assert_bytes(ws, row, replacement.encode())


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto_commit", "explicit_approve"])
async def test_pdf_can_be_deleted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: ComposerTrustMode) -> None:
    async with _workspace(tmp_path, monkeypatch) as ws:
        row = _assistant_file(ws, *_PDF)
        _preferences(ws, mode)
        result = await _compose(ws, _raw_tool_turn("delete", "delete_blob", {"blob_id": row["id"]}))
        (invocation,) = result.tool_invocations
        assert invocation.status is ComposerToolStatus.SUCCESS
        if mode == "explicit_approve":
            (proposal,) = await ws.sessions.list_composition_proposals(ws.session.id)
            assert (proposal.tool_name, proposal.status) == ("delete_blob", "pending")
            _assert_unchanged(ws, row, _PDF_BYTES)
            response = _accept(ws, proposal)
            assert response.status_code == 200, response.text
        assert not Path(row["storage_path"]).exists()
        assert ws.client.get(f"/api/sessions/{ws.session.id}/blobs/{row['id']}/content").status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["auto_commit", "explicit_approve"])
@pytest.mark.parametrize("tool", ["update_blob", "delete_blob"])
async def test_upload_stays_intact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: ComposerTrustMode, tool: str) -> None:
    async with _workspace(tmp_path, monkeypatch) as ws:
        row = _upload(ws, *_TEXT)
        _preferences(ws, mode)
        turn = _update(row["id"]) if tool == "update_blob" else _raw_tool_turn("edit", tool, {"blob_id": row["id"]})
        result = await _compose(ws, turn)
        (invocation,) = result.tool_invocations
        assert invocation.status is ComposerToolStatus.FAILED
        assert await ws.sessions.list_composition_proposals(ws.session.id) == []
        _assert_unchanged(ws, row, _TEXT[2])


@pytest.mark.parametrize("mime_type", sorted(STORAGE_MIME_TYPES))
def test_update_admission_tracks_text_types(mime_type: StorageMimeType) -> None:
    record = replace(_ready_blob_record(session_id=uuid4()), mime_type=mime_type)
    refusal = blobs._blob_update_type_refusal(_empty_state(), record)
    if mime_type in ALLOWED_MIME_TYPES:
        assert refusal is None
    else:
        assert refusal is not None and not refusal.success
        assert mime_type in refusal.validation.errors[0].message


@pytest.mark.asyncio
async def test_next_call_binds_the_uploaded_pdf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _workspace(tmp_path, monkeypatch) as ws:
        row = _upload(ws, *_PDF)
        _preferences(ws, "auto_commit")
        result = await _refused_update(ws, row, _bind(row["id"]))
        source = result.state.sources["source"]
        assert source.plugin == "blob_rows"
        (entry,) = source.options["blobs"]
        assert entry["blob_id"] == row["id"]
        assert entry["payload_ref"] == hashlib.sha256(_PDF_BYTES).hexdigest()
        saved = await ws.sessions.get_current_state(ws.session.id)
        assert saved is not None
        (stored_entry,) = saved.sources["source"]["options"]["blobs"]
        assert stored_entry == entry
        _assert_unchanged(ws, row, _PDF_BYTES)
